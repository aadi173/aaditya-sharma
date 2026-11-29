#!/usr/bin/env python3
"""Quality checker for the Ridgeline-style volunteer weather network data pack.

Usage:
    python checker.py /path/to/data_pack

The checker writes flags.csv to the current working directory. Coverage and
technician priorities are printed to the terminal. It uses only Python's
standard library and does not modify the supplied data pack.
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable

OUTPUT_FIELDS = [
    "station_id",
    "channel",
    "start_utc",
    "end_utc",
    "issue",
    "action",
    "note",
]
WEATHER_CHANNELS = (
    "temp_c",
    "rh_pct",
    "pressure_hpa",
    "wind_kmh",
    "wind_dir_deg",
    "rain_mm",
    "ghi_wm2",
)
COVERAGE_FIELDS = [
    "station_id",
    "channel",
    "expected_readings",
    "observed_readings",
    "reliable_readings",
    "excluded_readings",
    "unavailable_readings",
    "reliability_pct",
]
GPS_SUMMARY_FIELDS = [
    "station_id",
    "nmea_sentences",
    "checksum_valid_sentences",
    "checksum_invalid_sentences",
    "valid_rmc_fixes",
    "no_fix_rmc_sentences",
    "median_gps_lat",
    "median_gps_lon",
    "install_lat",
    "install_lon",
    "distance_from_install_m",
    "clock_offset_min",
    "location_check",
]


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def parse_timestamp(value: str) -> datetime | None:
    """Parse the pack's normal timestamp format, allowing seconds if present."""
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def fmt_timestamp(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else ""


def median(values: Iterable[float]) -> float | None:
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return statistics.median(clean) if clean else None


def as_number(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def consecutive_groups(items: list[datetime], step: timedelta) -> list[list[datetime]]:
    """Group sorted datetimes into runs separated by more than one interval."""
    if not items:
        return []
    ordered = sorted(set(items))
    groups: list[list[datetime]] = [[ordered[0]]]
    for item in ordered[1:]:
        if item - groups[-1][-1] == step:
            groups[-1].append(item)
        else:
            groups.append([item])
    return groups


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def nmea_coordinate(raw: str, hemisphere: str) -> float | None:
    """Convert NMEA ddmm.mmmm / dddmm.mmmm coordinates to decimal degrees."""
    try:
        number = float(raw)
        if not math.isfinite(number) or hemisphere not in {"N", "S", "E", "W"}:
            return None
        degrees = int(number // 100)
        minutes = number - degrees * 100
        limit = 90 if hemisphere in {"N", "S"} else 180
        if minutes < 0 or minutes >= 60 or degrees > limit or (degrees == limit and minutes != 0):
            return None
        result = degrees + minutes / 60
        if hemisphere in ("S", "W"):
            result = -result
        return result
    except (TypeError, ValueError):
        return None


def nmea_checksum_valid(sentence: str) -> bool:
    """Return whether an NMEA sentence has a valid two-digit XOR checksum."""
    sentence = sentence.strip()
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, checksum = sentence[1:].rsplit("*", 1)
    if not re.fullmatch(r"[0-9A-Fa-f]{2}", checksum):
        return False
    calculated = 0
    for character in body:
        calculated ^= ord(character)
    return calculated == int(checksum, 16)


def parse_nmea_datetime(hhmmss: str, ddmmyy: str) -> datetime | None:
    try:
        day = datetime.strptime(ddmmyy, "%d%m%y").date()
        raw = hhmmss.strip()
        hour = int(raw[0:2])
        minute = int(raw[2:4])
        seconds = float(raw[4:])
        whole = int(seconds)
        micros = int(round((seconds - whole) * 1_000_000))
        return datetime.combine(day, time(hour, minute, whole, micros))
    except (ValueError, TypeError, IndexError):
        return None


# ---------------------------------------------------------------------------
# Read input files
# ---------------------------------------------------------------------------

def read_stations(pack: Path) -> dict[str, dict[str, Any]]:
    path = pack / "stations.csv"
    if not path.exists():
        raise FileNotFoundError("stations.csv was not found in the data-pack folder")
    stations: dict[str, dict[str, Any]] = {}
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            station_id = (row.get("station_id") or "").strip()
            if not station_id:
                continue
            row["lat_num"] = as_number(row.get("lat"))
            row["lon_num"] = as_number(row.get("lon"))
            row["interval_num"] = as_number(row.get("logger_interval_min")) or 10.0
            try:
                row["installed_date"] = datetime.strptime(row.get("installed", ""), "%Y-%m-%d").date()
            except ValueError:
                row["installed_date"] = None
            stations[station_id] = row
    return stations


def read_data_files(pack: Path) -> dict[str, dict[str, Any]]:
    folder = pack / "data"
    if not folder.is_dir():
        raise FileNotFoundError("data/ folder was not found in the data-pack folder")
    result: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("*.csv")):
        station_id = path.stem
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            fields = reader.fieldnames or []
            if "timestamp_utc" not in fields:
                print(f"Warning: skipping {path.name}; no timestamp_utc column", file=sys.stderr)
                continue
            records = []
            for line_number, row in enumerate(reader, start=2):
                ts = parse_timestamp(row.get("timestamp_utc", ""))
                if ts is None:
                    continue
                records.append({
                    "raw_ts": ts,
                    "ts": ts,
                    "row": row,
                    "line_number": line_number,
                })
        if records:
            result[station_id] = {"path": path, "fields": fields, "records": records}
    return result


def read_maintenance(pack: Path) -> list[dict[str, Any]]:
    path = pack / "maintenance_log.md"
    if not path.exists():
        return []
    entries = []
    pattern = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(S\w+)\s+(.*)$")
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        note = match.group(3).strip()
        hour = 12
        time_match = re.search(r"(?:around|about|at)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", note, re.I)
        if time_match:
            hour = int(time_match.group(1))
            minute = int(time_match.group(2) or 0)
            suffix = (time_match.group(3) or "").lower()
            if suffix == "pm" and hour < 12:
                hour += 12
            elif suffix == "am" and hour == 12:
                hour = 0
        else:
            minute = 0
        entries.append({
            "date": day,
            "station_id": match.group(2),
            "note": note,
            "timestamp": datetime.combine(day, time(hour, minute)),
        })
    return entries


def read_gps(pack: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    folder = pack / "gps"
    if not folder.is_dir():
        return result
    for path in sorted(folder.glob("*.nmea")):
        entries = []
        coords = []
        statuses = Counter()
        sentence_count = 0
        checksum_valid_count = 0
        checksum_errors: list[datetime] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "," not in line:
                continue
            outer_text, sentence = line.split(",", 1)
            outer = parse_timestamp(outer_text)
            if outer is None:
                continue
            sentence = sentence.strip()
            sentence_count += 1
            if not nmea_checksum_valid(sentence):
                checksum_errors.append(outer)
                continue
            checksum_valid_count += 1
            body = sentence.rsplit("*", 1)[0]
            fields = body.split(",")
            sentence_type = fields[0][-3:] if fields and fields[0].startswith("$") else ""
            if sentence_type != "RMC" or len(fields) < 10:
                continue
            inner = parse_nmea_datetime(fields[1], fields[9])
            status = fields[2]
            statuses[status] += 1
            lat = nmea_coordinate(fields[3], fields[4]) if len(fields) > 5 else None
            lon = nmea_coordinate(fields[5], fields[6]) if len(fields) > 6 else None
            if status == "A" and lat is not None and lon is not None:
                coords.append((lat, lon))
            if inner is not None:
                entries.append({"outer": outer, "inner": inner, "status": status})
        offsets = [
            (entry["inner"] - entry["outer"]).total_seconds() / 60
            for entry in entries
        ]
        rounded = [int(round(value)) for value in offsets]
        counts = Counter(value for value in rounded if abs(value) >= 60)
        clock_offset = None
        first_affected = None
        if counts:
            candidate, count = counts.most_common(1)[0]
            if count >= 3 and count >= max(3, int(len(entries) * 0.10)):
                clock_offset = candidate
                affected = [
                    entry["outer"] for entry in entries
                    if abs((entry["inner"] - entry["outer"]).total_seconds() / 60 - candidate) < 1.0
                ]
                first_affected = min(affected) if affected else None
        result[path.stem] = {
            "entries": entries,
            "coordinates": coords,
            "statuses": statuses,
            "sentence_count": sentence_count,
            "checksum_valid_count": checksum_valid_count,
            "checksum_errors": sorted(set(checksum_errors)),
            "clock_offset_min": clock_offset,
            "first_affected_outer": first_affected,
        }
    return result


# ---------------------------------------------------------------------------
# Evidence-aware flag generation
# ---------------------------------------------------------------------------

class FlagCollector:
    def __init__(self) -> None:
        self.flags: list[dict[str, str]] = []

    def add(
        self,
        station_id: str,
        channel: str,
        start: datetime | None,
        end: datetime | None,
        issue: str,
        action: str,
        note: str,
    ) -> None:
        if action not in {"exclude", "correct", "keep"}:
            raise ValueError(f"Invalid action: {action}")
        self.flags.append({
            "station_id": station_id,
            "channel": channel,
            "start_utc": fmt_timestamp(start),
            "end_utc": fmt_timestamp(end),
            "issue": issue,
            "action": action,
            "note": note.strip(),
        })

    def write(self, path: Path) -> None:
        self.flags.sort(key=lambda f: (f["station_id"], f["start_utc"], f["channel"], f["issue"]))
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS)
            writer.writeheader()
            writer.writerows(self.flags)


def apply_gps_clock_corrections(
    data: dict[str, dict[str, Any]],
    gps: dict[str, dict[str, Any]],
    interval_by_station: dict[str, int],
    flags: FlagCollector,
) -> None:
    """Use an NMEA clock offset plus a CSV clock rollback to recover true UTC."""
    for station_id, gps_info in gps.items():
        if station_id not in data or gps_info.get("clock_offset_min") is None:
            continue
        records = data[station_id]["records"]
        offset = int(gps_info["clock_offset_min"])
        first_gps = gps_info.get("first_affected_outer")
        interval = timedelta(minutes=interval_by_station.get(station_id, 10))

        # A logger reset commonly appears as a backwards jump in the CSV row order.
        cut_index = None
        for index in range(1, len(records)):
            if records[index]["raw_ts"] < records[index - 1]["raw_ts"] - interval:
                if first_gps is None or records[index]["raw_ts"].date() >= first_gps.date():
                    cut_index = index
                    break

        # If the pack is already sorted, locate the first timestamp affected by GPS.
        if cut_index is None and first_gps is not None:
            expected_logger_time = first_gps - timedelta(minutes=offset)
            candidates = [
                i for i, record in enumerate(records)
                if record["raw_ts"] >= expected_logger_time - interval
            ]
            if candidates:
                cut_index = candidates[0]

        if cut_index is None:
            continue

        for record in records[cut_index:]:
            record["ts"] = record["raw_ts"] + timedelta(minutes=offset)
        corrected = [record["ts"] for record in records[cut_index:]]
        start = min(corrected)
        end = max(corrected)
        hours = offset / 60
        sign = "+" if offset >= 0 else ""
        flags.add(
            station_id,
            "timestamp_utc",
            start,
            end,
            "logger clock offset",
            "correct",
            f"GPS RMC time is {sign}{hours:g} hours from the logger prefix from {fmt_timestamp(first_gps)}; "
            f"shift post-reset records by {sign}{hours:g} hours and re-sort them.",
        )


def unique_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return one representative row per timestamp for statistical checks."""
    chosen: dict[datetime, dict[str, Any]] = {}
    for record in records:
        chosen.setdefault(record["ts"], record)
    return [chosen[t] for t in sorted(chosen)]


def flag_duplicates(
    station_id: str,
    records: list[dict[str, Any]],
    fields: list[str],
    interval: timedelta,
    flags: FlagCollector,
) -> None:
    by_time: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        by_time[record["ts"]].append(record)
    duplicate_times = sorted(ts for ts, group in by_time.items() if len(group) > 1)
    if not duplicate_times:
        return

    groups = consecutive_groups(duplicate_times, interval)
    for group_times in groups:
        same = True
        for ts in group_times:
            rows = by_time[ts]
            signatures = [tuple(row["row"].get(field, "") for field in fields if field != "timestamp_utc") for row in rows]
            if len(set(signatures)) > 1:
                same = False
                break
        if same:
            action = "correct"
            issue = "duplicate records"
            note = (
                f"{len(group_times)} timestamps have identical repeated rows; retain one record per timestamp "
                "and remove the duplicate copies."
            )
        else:
            action = "exclude"
            issue = "conflicting duplicate timestamps"
            note = (
                f"{len(group_times)} timestamps have more than one different sensor row; "
                "the affected values cannot be resolved from this file alone."
            )
        flags.add(station_id, "timestamp_utc", group_times[0], group_times[-1], issue, action, note)


def flag_missing_intervals(
    station_id: str,
    records: list[dict[str, Any]],
    expected_start: datetime,
    expected_end: datetime,
    interval: timedelta,
    installed: date | None,
    flags: FlagCollector,
) -> None:
    present = {record["ts"] for record in records}
    start = max(expected_start, datetime.combine(installed, time.min)) if installed else expected_start
    missing = []
    current = start
    while current <= expected_end:
        if current not in present:
            missing.append(current)
        current += interval
    if not missing:
        return
    for group in consecutive_groups(missing, interval):
        duration = len(group) * interval.total_seconds() / 3600
        flags.add(
            station_id,
            "all",
            group[0],
            group[-1],
            "missing observations",
            "exclude",
            f"{len(group)} expected {int(interval.total_seconds() // 60)}-minute records are absent "
            f"({duration:.1f} hours); no channel values are available for this period.",
        )


def numeric_runs(
    records: list[dict[str, Any]],
    channel: str,
    predicate,
) -> list[list[dict[str, Any]]]:
    runs: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for record in records:
        value = as_number(record["row"].get(channel))
        if value is not None and predicate(value):
            current.append(record)
        else:
            if current:
                runs.append(current)
                current = []
    if current:
        runs.append(current)
    return runs


def flag_missing_channel_values(
    station_id: str,
    records: list[dict[str, Any]],
    fields: list[str],
    interval: timedelta,
    flags: FlagCollector,
) -> None:
    """Flag missing or non-numeric channel values even when a row exists."""
    for channel in WEATHER_CHANNELS:
        if channel not in fields:
            continue
        missing_times = [
            record["ts"] for record in records
            if as_number(record["row"].get(channel)) is None
        ]
        for group in consecutive_groups(missing_times, interval):
            flags.add(
                station_id,
                channel,
                group[0],
                group[-1],
                "missing channel values",
                "exclude",
                f"{len(group)} timestamped row(s) have a blank or non-numeric {channel} value; those readings cannot be used.",
            )


def flag_unphysical_channel_values(
    station_id: str,
    records: list[dict[str, Any]],
    fields: list[str],
    interval: timedelta,
    flags: FlagCollector,
) -> None:
    """Catch individual values outside broad physical bounds for the channel."""
    bounds = {
        "temp_c": (-90.0, 60.0),
        "rh_pct": (0.0, 100.0),
        "pressure_hpa": (250.0, 1100.0),
        "wind_kmh": (0.0, 300.0),
        "wind_dir_deg": (0.0, 360.0),
        "rain_mm": (0.0, 1000.0),
        "ghi_wm2": (0.0, 1600.0),
    }
    for channel, (low, high) in bounds.items():
        if channel not in fields:
            continue
        invalid = []
        for record in records:
            value = as_number(record["row"].get(channel))
            if value is None or low <= value <= high:
                continue
            ts = record["ts"]
            already_excluded = any(
                flag["station_id"] == station_id
                and flag["channel"] in {channel, "all", "timestamp_utc"}
                and flag["action"] == "exclude"
                and (start := parse_timestamp(flag.get("start_utc", ""))) is not None
                and (end := parse_timestamp(flag.get("end_utc", ""))) is not None
                and start <= ts <= end
                for flag in flags.flags
            )
            if not already_excluded:
                invalid.append(record)
        for group in consecutive_groups([record["ts"] for record in invalid], interval):
            flags.add(
                station_id,
                channel,
                group[0],
                group[-1],
                "physically invalid values",
                "exclude",
                f"{len(group)} reading(s) fall outside the broad plausible range {low:g} to {high:g} for {channel}; exclude these values pending verification.",
            )


def flag_sensor_ranges_and_stuck_values(
    station_id: str,
    records: list[dict[str, Any]],
    fields: list[str],
    interval: timedelta,
    flags: FlagCollector,
) -> None:
    # Relative humidity cannot physically exceed 100%. A long saturated run
    # plus values above 100% is stronger evidence than a single 100% reading.
    if "rh_pct" in fields:
        for run in numeric_runs(records, "rh_pct", lambda value: value >= 100.0):
            duration = len(run) * interval.total_seconds() / 3600
            values = [as_number(r["row"].get("rh_pct")) for r in run]
            if duration >= 12 and any(value is not None and value > 100 for value in values):
                flags.add(
                    station_id,
                    "rh_pct",
                    run[0]["ts"],
                    run[-1]["ts"],
                    "sustained saturated / out-of-range humidity",
                    "exclude",
                    f"Humidity stays at 100–{max(values):g}% for {duration:.1f} hours; "
                    "values above 100% are invalid and the sustained saturation indicates a sensor fault.",
                )

    # Exact multi-hour temperature/pressure plateaus are not expected from
    # these continuously sampled outdoor channels. Rain and nighttime GHI are
    # deliberately excluded because long runs of zero can be genuine.
    for channel in ("temp_c", "pressure_hpa"):
        if channel not in fields:
            continue
        run: list[dict[str, Any]] = []
        previous = None
        for record in records:
            value = as_number(record["row"].get(channel))
            if value is not None and previous is not None and value == previous:
                run.append(record)
            else:
                if len(run) >= 2:
                    duration = len(run) * interval.total_seconds() / 3600
                    if duration >= 12:
                        flags.add(
                            station_id,
                            channel,
                            run[0]["ts"],
                            run[-1]["ts"],
                            "sensor flatline",
                            "exclude",
                            f"The channel repeats exactly {previous:g} for {duration:.1f} hours "
                            f"({len(run)} consecutive records); this is consistent with a stuck sensor or logger value.",
                        )
                run = [record] if value is not None else []
            previous = value
        if len(run) >= 2:
            duration = len(run) * interval.total_seconds() / 3600
            if duration >= 12:
                flags.add(
                    station_id,
                    channel,
                    run[0]["ts"],
                    run[-1]["ts"],
                    "sensor flatline",
                    "exclude",
                    f"The channel repeats exactly {previous:g} for {duration:.1f} hours "
                    f"({len(run)} consecutive records); this is consistent with a stuck sensor or logger value.",
                )

    # Catch isolated impossible temperature jumps that immediately return to
    # the neighbouring values. A lone extreme value is treated differently
    # from a persistent weather event.
    spike_thresholds = {"temp_c": 20.0, "rh_pct": 40.0, "pressure_hpa": 8.0, "wind_kmh": 30.0}
    for channel, threshold in spike_thresholds.items():
        if channel not in fields:
            continue
        spikes = []
        for index in range(1, len(records) - 1):
            before = as_number(records[index - 1]["row"].get(channel))
            value = as_number(records[index]["row"].get(channel))
            after = as_number(records[index + 1]["row"].get(channel))
            if before is None or value is None or after is None:
                continue
            if abs(value - before) >= threshold and abs(value - after) >= threshold and abs(before - after) <= threshold / 3:
                spikes.append(records[index])
        for record in spikes:
            value = as_number(record["row"].get(channel))
            flags.add(
                station_id,
                channel,
                record["ts"],
                record["ts"],
                "isolated sensor spike",
                "exclude",
                f"A single {value:g} reading differs by at least {threshold:g} from both adjacent readings, "
                "which return to the same local level; exclude this isolated point only.",
            )


def maintenance_for_station(
    entries: list[dict[str, Any]], station_id: str, text_terms: tuple[str, ...]
) -> list[dict[str, Any]]:
    result = []
    for entry in entries:
        if entry["station_id"] != station_id:
            continue
        text = entry["note"].lower()
        if all(term in text for term in text_terms):
            result.append(entry)
    return sorted(result, key=lambda item: item["timestamp"])


def daily_rain_totals(records: list[dict[str, Any]]) -> dict[date, float]:
    totals: dict[date, float] = defaultdict(float)
    seen = set()
    for record in records:
        ts = record["ts"]
        if ts in seen:
            continue
        seen.add(ts)
        rain = as_number(record["row"].get("rain_mm"))
        if rain is not None:
            totals[ts.date()] += max(0.0, rain)
    return dict(totals)


def flag_rain_gauge_issues(
    station_id: str,
    data: dict[str, dict[str, Any]],
    records: list[dict[str, Any]],
    maintenance: list[dict[str, Any]],
    interval: timedelta,
    flags: FlagCollector,
) -> None:
    if not records or "rain_mm" not in data[station_id]["fields"]:
        return
    clean_notes = maintenance_for_station(maintenance, station_id, ("rain gauge",))
    clean_notes = [
        entry for entry in clean_notes
        if any(word in entry["note"].lower() for word in ("clean", "clear", "leaves", "nest", "blocked"))
    ]
    if not clean_notes:
        return

    # Detect consecutive days when the rest of the network records rain but
    # this station remains dry, then bound the suspect interval at the logged
    # physical cleaning.
    station_daily = daily_rain_totals(records)
    peers_daily = {
        sid: daily_rain_totals(info["records"])
        for sid, info in data.items() if sid != station_id and "rain_mm" in info["fields"]
    }
    all_days = sorted(set(station_daily).union(*(set(x) for x in peers_daily.values()))) if peers_daily else []
    suspect_days = []
    for day in all_days:
        peer_values = [totals.get(day, 0.0) for totals in peers_daily.values()]
        peer_median = median(peer_values)
        own = station_daily.get(day, 0.0)
        if peer_median is not None and peer_median >= 5.0 and own <= max(0.2, peer_median * 0.10):
            suspect_days.append(day)

    # Keep only runs of at least two consecutive network-rainy days.
    day_groups: list[list[date]] = []
    for day in suspect_days:
        if not day_groups or day - day_groups[-1][-1] != timedelta(days=1):
            day_groups.append([day])
        else:
            day_groups[-1].append(day)
    for group in day_groups:
        if len(group) < 2:
            continue
        note = next((item for item in clean_notes if item["date"] >= group[0]), clean_notes[-1])
        start = datetime.combine(group[0], time.min)
        end = note["timestamp"] - interval
        flags.add(
            station_id,
            "rain_mm",
            start,
            end,
            "probable rain-gauge undercatch",
            "exclude",
            f"During the logged blockage, this station recorded little or no rain on {len(group)} consecutive "
            "network-rainy days; neighbouring stations recorded a median of at least 5 mm/day and the funnel was cleaned.",
        )

    # A large burst on the cleaning date can be trapped water/debris being
    # released rather than rain. Require a high daily total versus peers and
    # multiple consecutive high 10-minute values.
    for note in clean_notes:
        day = note["date"]
        own_total = station_daily.get(day, 0.0)
        peer_values = [totals.get(day, 0.0) for totals in peers_daily.values()]
        peer_med = median(peer_values) or 0.0
        high = [
            record for record in records
            if record["ts"].date() == day and (as_number(record["row"].get("rain_mm")) or 0.0) >= 10.0
        ]
        if own_total <= max(10.0, peer_med * 8.0) or len(high) < 2:
            continue
        high.sort(key=lambda item: item["ts"])
        burst_groups: list[list[dict[str, Any]]] = []
        for record in high:
            if not burst_groups or record["ts"] - burst_groups[-1][-1]["ts"] != interval:
                burst_groups.append([record])
            else:
                burst_groups[-1].append(record)
        for group in burst_groups:
            if len(group) >= 2:
                amount = sum(as_number(item["row"].get("rain_mm")) or 0.0 for item in group)
                values = ", ".join(f"{as_number(item['row'].get('rain_mm')):g}" for item in group)
                flags.add(
                    station_id,
                    "rain_mm",
                    group[0]["ts"],
                    group[-1]["ts"],
                    "possible post-cleaning gauge dump",
                    "exclude",
                    f"The gauge records {amount:.1f} mm in {len(group)} consecutive intervals ({values}) on the cleaning date, "
                    f"while the network median daily total is {peer_med:.1f} mm; likely accumulated water was released.",
                )


def detect_network_step(
    station_id: str,
    data: dict[str, dict[str, Any]],
    channel: str,
    interval_minutes: int,
    threshold: float,
    mode: str,
    not_before: datetime | None = None,
) -> tuple[datetime, float, float] | None:
    """Find an abrupt, persistent sensor change against peer stations.

    A rolling peer-relative shift is not enough on its own: local weather and
    terrain can make one station differ from the network. This check also
    requires a sharp single-interval change at the same time that peers do not
    show the same change, followed by a persistent offset.
    """
    target_records = unique_records(data[station_id]["records"])
    peer_maps: dict[str, dict[datetime, float | None]] = {}
    for other_id, info in data.items():
        if other_id == station_id or channel not in info["fields"]:
            continue
        peer_maps[other_id] = {
            record["ts"]: as_number(record["row"].get(channel))
            for record in unique_records(info["records"])
        }
    if len(peer_maps) < 2:
        return None

    target = {record["ts"]: as_number(record["row"].get(channel)) for record in target_records}
    times = sorted(ts for ts, value in target.items() if value is not None)
    step = timedelta(minutes=interval_minutes)

    def peer_at(ts: datetime) -> float | None:
        return median(mapping.get(ts) for mapping in peer_maps.values())

    peer_values = {ts: peer_at(ts) for ts in times}

    for index in range(1, len(times) - 42):
        ts = times[index]
        if not_before is not None and ts < not_before:
            continue
        previous_ts = times[index - 1]
        if ts - previous_ts != step:
            continue
        own_before, own_now = target.get(previous_ts), target.get(ts)
        peer_before, peer_now = peer_values.get(previous_ts), peer_values.get(ts)
        if None in (own_before, own_now, peer_before, peer_now):
            continue

        if mode == "pressure":
            # Large target jump, absent from the network-wide pressure change.
            peer_change = peer_now - peer_before
            relative_change = (own_now - peer_now) - (own_before - peer_before)
            if abs(relative_change) < threshold or abs(peer_change) > 2.5:
                continue
            before_times = [ts - step * offset for offset in range(6, 0, -1)]
            after_times = [ts + step * offset for offset in range(0, 6)]
            later_times = [ts + step * offset for offset in range(36, 42)]
            if any(t not in target or peer_values.get(t) is None for t in before_times + after_times + later_times):
                continue
            before_residual = median(target[t] - peer_values[t] for t in before_times)
            after_residual = median(target[t] - peer_values[t] for t in after_times)
            later_residual = median(target[t] - peer_values[t] for t in later_times)
            if before_residual is None or after_residual is None or later_residual is None:
                continue
            if abs(after_residual - before_residual) < threshold or abs(later_residual - after_residual) > 2.5:
                continue
            return ts, before_residual, after_residual

        if mode == "ratio":
            # A sharp wind-speed collapse at this station, not a network lull.
            if own_before <= 0.2 or peer_before <= 0.2 or peer_now <= 0.2:
                continue
            ratio_before = own_before / peer_before
            ratio_now = own_now / peer_now
            if ratio_before < 0.5 or ratio_now > ratio_before * 0.5 or ratio_now > 0.45:
                continue
            if own_now > own_before * 0.25 or peer_now < peer_before * 0.7:
                continue
            future_times = [ts + step * offset for offset in range(36, 42)]
            if any(t not in target or peer_values.get(t) is None or peer_values[t] <= 0.2 for t in future_times):
                continue
            future_ratio = median(target[t] / peer_values[t] for t in future_times)
            if future_ratio is None or future_ratio > 0.50:
                continue
            return ts, ratio_before, ratio_now

    return None


def flag_network_sensor_steps(
    station_id: str,
    data: dict[str, dict[str, Any]],
    global_end: datetime,
    interval_minutes: int,
    maintenance: list[dict[str, Any]],
    flags: FlagCollector,
) -> None:
    fields = data[station_id]["fields"]
    if "pressure_hpa" in fields:
        pressure_notes = maintenance_for_station(maintenance, station_id, ("pressure",))
        pressure_boundary = min((entry["timestamp"] for entry in pressure_notes), default=None)
        result = detect_network_step(
            station_id, data, "pressure_hpa", interval_minutes, 5.0, "pressure", pressure_boundary
        )
        if result:
            start, before, after = result
            extra = " A pressure-board replacement without calibration is recorded in the maintenance log." if pressure_notes else ""
            flags.add(
                station_id,
                "pressure_hpa",
                start,
                global_end,
                "persistent pressure step",
                "exclude",
                f"Pressure shifts by {after - before:+.1f} hPa relative to the peer-station median at {fmt_timestamp(start)} "
                f"and the offset persists; no calibration value is available.{extra}",
            )

    if "wind_kmh" in fields:
        wind_notes = maintenance_for_station(maintenance, station_id, ("anemometer",))
        wind_boundary = min((entry["timestamp"] for entry in wind_notes), default=None)
        result = detect_network_step(
            station_id, data, "wind_kmh", interval_minutes, 0.50, "ratio", wind_boundary
        )
        if result:
            start, before, after = result
            peer_lookup = {}
            for other_id, info in data.items():
                if other_id == station_id or "wind_kmh" not in info["fields"]:
                    continue
                peer_lookup[other_id] = {
                    r["ts"]: as_number(r["row"].get("wind_kmh")) for r in unique_records(info["records"])
                }
            ratios = []
            for record in unique_records(data[station_id]["records"]):
                ts = record["ts"]
                if start <= ts < start + timedelta(days=7):
                    peer = median(mapping.get(ts) for mapping in peer_lookup.values())
                    own = as_number(record["row"].get("wind_kmh"))
                    if peer is not None and own is not None and peer > 0.2:
                        ratios.append(own / peer)
            impact = median(ratios)
            impact_text = f"; the following week the median was {impact:.0%} of peer speeds" if impact is not None else ""
            extra = " The maintenance log records a different-brand anemometer replacement." if wind_notes else ""
            flags.add(
                station_id,
                "wind_kmh",
                start,
                global_end,
                "persistent wind-speed scale change",
                "exclude",
                f"Wind speed falls from a peer-relative ratio of {before:.2f} to {after:.2f} and remains low{impact_text}; "
                f"the new sensor's scale/compatibility needs checking.{extra}",
            )


def flag_painted_shield_temperature(
    station_id: str,
    data: dict[str, dict[str, Any]],
    maintenance: list[dict[str, Any]],
    global_end: datetime,
    flags: FlagCollector,
) -> None:
    entries = maintenance_for_station(maintenance, station_id, ("paint",))
    if not entries or "temp_c" not in data[station_id]["fields"] or "ghi_wm2" not in data[station_id]["fields"]:
        return
    entry = next((item for item in entries if "post" in item["note"].lower() or "shield" in item["note"].lower()), entries[0])
    boundary = datetime.combine(entry["date"], time.min)

    values_by_time: dict[datetime, float] = {}
    ghi_by_time: dict[datetime, float] = {}
    for record in unique_records(data[station_id]["records"]):
        temp = as_number(record["row"].get("temp_c"))
        ghi = as_number(record["row"].get("ghi_wm2"))
        if temp is not None and ghi is not None:
            values_by_time[record["ts"]] = temp
            ghi_by_time[record["ts"]] = ghi

    # Index peer readings once; repeatedly scanning every peer file for each
    # timestamp is needlessly expensive on multi-week, 10-minute datasets.
    peer_values_by_time: dict[str, dict[datetime, float | None]] = {}
    for other_id, info in data.items():
        if other_id == station_id or "temp_c" not in info["fields"]:
            continue
        peer_values_by_time[other_id] = {
            record["ts"]: as_number(record["row"].get("temp_c"))
            for record in unique_records(info["records"])
        }

    pre_day, post_day, pre_night, post_night = [], [], [], []
    for ts, temp in values_by_time.items():
        peers = [mapping[ts] for mapping in peer_values_by_time.values() if ts in mapping]
        peer = median(peers)
        if peer is None:
            continue
        residual = temp - peer
        daylight = ghi_by_time[ts] >= 100
        if ts < boundary:
            (pre_day if daylight else pre_night).append(residual)
        elif ts >= boundary + timedelta(days=1):
            (post_day if daylight else post_night).append(residual)
    before_day, after_day = median(pre_day), median(post_day)
    before_night, after_night = median(pre_night), median(post_night)
    if None in (before_day, after_day, before_night, after_night):
        return
    day_shift = after_day - before_day
    night_shift = after_night - before_night
    if day_shift >= 0.9 and abs(night_shift) <= 0.7:
        flags.add(
            station_id,
            "temp_c",
            boundary,
            global_end,
            "possible daytime exposure bias",
            "keep",
            f"After the post was painted, daytime temperature residual rises by {day_shift:.1f}°C versus peer stations, "
            f"while the night-time change is only {night_shift:+.1f}°C; retain for now and inspect shield exposure/reflective surfaces.",
        )


def flag_gps_metadata(
    station_id: str,
    station: dict[str, Any],
    gps_info: dict[str, Any],
    start: datetime,
    end: datetime,
    flags: FlagCollector,
) -> None:
    coords = gps_info.get("coordinates", [])
    lat_install, lon_install = station.get("lat_num"), station.get("lon_num")
    if not coords or lat_install is None or lon_install is None:
        return
    gps_lat = median(lat for lat, _ in coords)
    gps_lon = median(lon for _, lon in coords)
    if gps_lat is None or gps_lon is None:
        return
    distance = haversine_m(lat_install, lon_install, gps_lat, gps_lon)
    if distance > 1000:
        flags.add(
            station_id,
            "metadata",
            start,
            end,
            "GPS / installation-coordinate mismatch",
            "correct",
            f"{len(coords)} valid GPS fixes cluster near {gps_lat:.5f}, {gps_lon:.5f}, about {distance / 1000:.2f} km "
            f"from stations.csv; verify the installation sheet and correct the coordinate if the receiver location is confirmed.",
        )


# ---------------------------------------------------------------------------
# Coverage and technician outputs
# ---------------------------------------------------------------------------

def flag_gps_checksum_issues(gps: dict[str, dict[str, Any]], flags: FlagCollector) -> None:
    """Report damaged NMEA sentences while retaining other valid GPS evidence."""
    for station_id, info in gps.items():
        bad_times = info.get("checksum_errors", [])
        for group in consecutive_groups(bad_times, timedelta(hours=1)):
            flags.add(
                station_id,
                "metadata",
                group[0],
                group[-1],
                "invalid GPS sentence checksum",
                "exclude",
                f"{len(group)} GPS logger record(s) contain an invalid or missing NMEA checksum; ignore those sentences for GPS clock and location checks.",
            )


def expected_timestamps(
    start: datetime, end: datetime, anchor: datetime, interval_minutes: int
) -> list[datetime]:
    """Create the expected logger grid, aligned to the pack's first timestamp."""
    step = timedelta(minutes=interval_minutes)
    if start > end:
        return []
    offset = (start - anchor).total_seconds()
    steps = max(0, math.ceil(offset / step.total_seconds()))
    current = anchor + step * steps
    result = []
    while current <= end:
        result.append(current)
        current += step
    return result


def flag_excludes_timestamp(
    flag: dict[str, str], station_id: str, channel: str, ts: datetime
) -> bool:
    if flag["station_id"] != station_id:
        return False
    if flag["action"] != "exclude" or flag["channel"] not in {channel, "all", "timestamp_utc"}:
        return False
    start = parse_timestamp(flag.get("start_utc", ""))
    end = parse_timestamp(flag.get("end_utc", ""))
    return start is not None and end is not None and start <= ts <= end


def build_coverage(
    data: dict[str, dict[str, Any]],
    stations: dict[str, dict[str, Any]],
    flags: list[dict[str, str]],
    global_start: datetime,
    global_end: datetime,
) -> list[dict[str, str]]:
    """Count reliable observations by station and weather channel."""
    result: list[dict[str, str]] = []
    for station_id, info in sorted(data.items()):
        station = stations.get(station_id, {})
        install_date = station.get("installed_date")
        install_start = datetime.combine(install_date, time.min) if install_date else global_start
        expected_start = max(global_start, install_start)
        interval = max(1, int(round(station.get("interval_num", 10))))
        grid = expected_timestamps(expected_start, global_end, global_start, interval)
        grid_set = set(grid)
        by_timestamp: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
        for record in info["records"]:
            by_timestamp[record["ts"]].append(record)

        for channel in WEATHER_CHANNELS:
            if channel not in info["fields"]:
                continue
            observed = {
                ts for ts in grid_set
                if any(as_number(record["row"].get(channel)) is not None for record in by_timestamp.get(ts, []))
            }
            excluded = {
                ts for ts in observed
                if any(flag_excludes_timestamp(flag, station_id, channel, ts) for flag in flags)
            }
            reliable = observed - excluded
            expected_count = len(grid)
            result.append({
                "station_id": station_id,
                "channel": channel,
                "expected_readings": str(expected_count),
                "observed_readings": str(len(observed)),
                "reliable_readings": str(len(reliable)),
                "excluded_readings": str(len(excluded)),
                "unavailable_readings": str(expected_count - len(reliable)),
                "reliability_pct": f"{(100.0 * len(reliable) / expected_count) if expected_count else 0.0:.1f}",
            })
    return result


def write_dict_rows(path: Path, fields: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def build_gps_summary(
    gps: dict[str, dict[str, Any]], stations: dict[str, dict[str, Any]]
) -> list[dict[str, str]]:
    rows = []
    for station_id, info in sorted(gps.items()):
        coords = info.get("coordinates", [])
        gps_lat = median(lat for lat, _ in coords)
        gps_lon = median(lon for _, lon in coords)
        station = stations.get(station_id, {})
        install_lat, install_lon = station.get("lat_num"), station.get("lon_num")
        distance = None
        if None not in (gps_lat, gps_lon, install_lat, install_lon):
            distance = haversine_m(install_lat, install_lon, gps_lat, gps_lon)
        rows.append({
            "station_id": station_id,
            "nmea_sentences": str(info.get("sentence_count", 0)),
            "checksum_valid_sentences": str(info.get("checksum_valid_count", 0)),
            "checksum_invalid_sentences": str(len(info.get("checksum_errors", []))),
            "valid_rmc_fixes": str(len(coords)),
            "no_fix_rmc_sentences": str(info.get("statuses", {}).get("V", 0)),
            "median_gps_lat": f"{gps_lat:.6f}" if gps_lat is not None else "",
            "median_gps_lon": f"{gps_lon:.6f}" if gps_lon is not None else "",
            "install_lat": f"{install_lat:.6f}" if install_lat is not None else "",
            "install_lon": f"{install_lon:.6f}" if install_lon is not None else "",
            "distance_from_install_m": f"{distance:.1f}" if distance is not None else "",
            "clock_offset_min": str(info.get("clock_offset_min") if info.get("clock_offset_min") is not None else ""),
            "location_check": (
                "mismatch over 1 km" if distance is not None and distance > 1000
                else "within 1 km" if distance is not None
                else "not enough valid fixes"
            ),
        })
    return rows


def recommended_field_action(issue: str) -> str:
    issue_lower = issue.lower()
    if "pressure" in issue_lower:
        return "Bring a calibrated reference barometer or calibration kit. Compare the replacement board with the reference, calibrate or replace it, and record the as-found and as-left readings; do not apply an unverified historical offset."
    if "wind" in issue_lower or "anemometer" in issue_lower:
        return "Check the anemometer model, logger scale setting, wiring, and rotation against a reference. Correct the configuration or replace the incompatible sensor, then record the verification."
    if "humidity" in issue_lower or "saturated" in issue_lower:
        return "Inspect the humidity sensor and shield, compare it with a reference hygrometer, and clean or replace it if it remains saturated."
    if "rain" in issue_lower or "gauge" in issue_lower:
        return "Inspect the funnel, tipping bucket, and level; clear obstructions and test the bucket with a measured water volume."
    if "temperature" in issue_lower or "flatline" in issue_lower or "spike" in issue_lower:
        return "Inspect the temperature probe, cable, logger connection, and radiation shield; compare against a reference and replace a failed probe."
    return "Inspect the affected sensor and logger connection, compare with a reference instrument, and record any calibration or replacement."


def write_technician_report(
    path: Path,
    stations: dict[str, dict[str, Any]],
    maintenance: list[dict[str, Any]],
    flags: list[dict[str, str]],
    coverage: list[dict[str, str]],
    global_start: datetime,
    global_end: datetime,
) -> None:
    coverage_map = {(row["station_id"], row["channel"]): row for row in coverage}
    candidates: dict[str, dict[str, Any]] = {}
    for flag in flags:
        if flag["action"] != "exclude" or flag["channel"] not in WEATHER_CHANNELS:
            continue
        station_id = flag["station_id"]
        candidate = candidates.setdefault(station_id, {"issues": [], "channels": set(), "flags": []})
        candidate["issues"].append(flag["issue"])
        candidate["channels"].add(flag["channel"])
        candidate["flags"].append(flag)

    ranked = []
    for station_id, candidate in candidates.items():
        channel_rows = [coverage_map.get((station_id, channel)) for channel in candidate["channels"]]
        channel_rows = [row for row in channel_rows if row]
        candidate["affected"] = sum(int(row["excluded_readings"]) for row in channel_rows)
        candidate["expected"] = sum(int(row["expected_readings"]) for row in channel_rows)
        ranked.append((candidate["affected"], station_id, candidate))
    ranked.sort(key=lambda item: (-item[0], item[1]))

    lines = [
        "# Technician visit recommendation",
        "",
        f"Data period: {fmt_timestamp(global_start)} to {fmt_timestamp(global_end)} UTC.",
        "",
        "Visit ranking counts observed weather readings excluded by channel-specific fault flags; missing network records do not count as readings a repair can recover.",
        "",
        "## Recommended visit",
    ]
    if ranked:
        _, station_id, candidate = ranked[0]
        station = stations.get(station_id, {})
        station_name = station.get("name", "")
        label = f"{station_id} — {station_name}" if station_name else station_id
        affected_pct = 100.0 * candidate["affected"] / candidate["expected"] if candidate["expected"] else 0.0
        top_flag = max(
            candidate["flags"],
            key=lambda item: (
                (parse_timestamp(item["end_utc"]) or global_end) - (parse_timestamp(item["start_utc"]) or global_start)
            ),
        )
        lines.extend([
            f"**{label}**",
            "",
            f"The checker excludes {candidate['affected']:,} observed readings across {len(candidate['channels'])} affected channel(s) at this station ({affected_pct:.1f}% of the expected readings in those channels). The largest persistent issue is **{top_flag['issue']}** in `{top_flag['channel']}` from {top_flag['start_utc']} to {top_flag['end_utc']} UTC.",
            "",
            f"- Evidence: {top_flag['note']}",
        ])
        notes = [entry["note"] for entry in maintenance if entry["station_id"] == station_id]
        if notes:
            lines.append(f"- Notebook evidence: {notes[-1]}")
        lines.extend([
            f"- Suggested field work: {recommended_field_action(top_flag['issue'])}",
            "- Data handling: keep the flagged historical interval excluded unless the technician finds an independent calibration or reference record that supports a correction. New readings can be used after the repair is verified.",
        ])
        if len(ranked) > 1:
            _, runner_id, runner = ranked[1]
            runner_station = stations.get(runner_id, {})
            runner_name = runner_station.get("name", "")
            runner_label = f"{runner_id} — {runner_name}" if runner_name else runner_id
            runner_flag = runner["flags"][0]
            lines.extend([
                "",
                "## Next station if time allows",
                f"**{runner_label}** — {runner['affected']:,} observed readings are excluded across its affected channels. The leading issue is **{runner_flag['issue']}** in `{runner_flag['channel']}`. {runner_flag['note']}",
            ])
    else:
        lines.extend([
            "No channel-specific repair issue was flagged in the data. Review stations with the lowest channel coverage and check their logger, power, and communications before dispatch.",
        ])

    lines.extend([
        "",
        "## How to use the spring data",
        "Use reliable readings from every station, channel by channel. Exclude only the flagged channel and time range; `all` or conflicting-timestamp exclusions affect every channel for that interval. Apply timestamp corrections described in the flags. Keep readings marked `keep`. The coverage file reports reliable versus expected readings and is not a station-wide pass/fail score.",
        "",
    ])
    path.write_text("\n".join(lines), encoding="utf-8")


def add_technician_recommendation_to_flags(
    flags: list[dict[str, str]],
    coverage: list[dict[str, str]],
    stations: dict[str, dict[str, Any]],
    global_start: datetime,
    global_end: datetime,
) -> None:
    """Put the Q2 destination in the note of its highest-priority issue row."""
    coverage_map = {(row["station_id"], row["channel"]): row for row in coverage}
    candidates: dict[str, dict[str, Any]] = {}
    for flag in flags:
        if flag["action"] != "exclude" or flag["channel"] not in WEATHER_CHANNELS:
            continue
        candidate = candidates.setdefault(
            flag["station_id"], {"channels": set(), "flags": []}
        )
        candidate["channels"].add(flag["channel"])
        candidate["flags"].append(flag)

    ranked = []
    for station_id, candidate in candidates.items():
        affected = sum(
            int(coverage_map[(station_id, channel)]["excluded_readings"])
            for channel in candidate["channels"]
            if (station_id, channel) in coverage_map
        )
        ranked.append((affected, station_id, candidate))
    if not ranked:
        return
    ranked.sort(key=lambda item: (-item[0], item[1]))
    affected, station_id, candidate = ranked[0]
    if affected <= 0:
        return

    station_name = stations.get(station_id, {}).get("name", "")
    label = f"{station_id} ({station_name})" if station_name else station_id
    issue_flag = max(
        candidate["flags"],
        key=lambda flag: (
            (parse_timestamp(flag["end_utc"]) or global_end)
            - (parse_timestamp(flag["start_utc"]) or global_start)
        ),
    )
    issue_flag["note"] = (
        f"Q2 technician recommendation: visit {label}; {affected:,} observed readings are excluded across its flagged weather channels. "
        + issue_flag["note"]
    )


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------

def run(pack: Path, output: Path) -> int:
    pack = pack.expanduser().resolve()
    if not pack.is_dir():
        raise NotADirectoryError(f"Data-pack folder does not exist: {pack}")

    stations = read_stations(pack)
    data = read_data_files(pack)
    if not data:
        raise ValueError("No usable station CSV files were found in data/")
    maintenance = read_maintenance(pack)
    gps = read_gps(pack)

    interval_by_station = {
        station_id: max(1, int(round(stations.get(station_id, {}).get("interval_num", 10))))
        for station_id in data
    }

    flags = FlagCollector()

    # First reconcile logger clock resets with the independent NMEA clock.
    apply_gps_clock_corrections(data, gps, interval_by_station, flags)
    flag_gps_checksum_issues(gps, flags)

    all_times = [record["ts"] for info in data.values() for record in info["records"]]
    global_start, global_end = min(all_times), max(all_times)

    # Each station is checked independently for timing and channel quality.
    for station_id, info in data.items():
        interval_minutes = interval_by_station[station_id]
        interval = timedelta(minutes=interval_minutes)
        records = sorted(info["records"], key=lambda item: (item["ts"], item["line_number"]))
        flag_duplicates(station_id, records, info["fields"], interval, flags)
        station = stations.get(station_id, {})
        flag_missing_intervals(
            station_id,
            records,
            global_start,
            global_end,
            interval,
            station.get("installed_date"),
            flags,
        )
        clean = unique_records(records)
        flag_missing_channel_values(station_id, clean, info["fields"], interval, flags)
        flag_sensor_ranges_and_stuck_values(station_id, clean, info["fields"], interval, flags)
        flag_unphysical_channel_values(station_id, clean, info["fields"], interval, flags)
        flag_rain_gauge_issues(station_id, data, clean, maintenance, interval, flags)
        flag_network_sensor_steps(station_id, data, global_end, interval_minutes, maintenance, flags)
        flag_painted_shield_temperature(station_id, data, maintenance, global_end, flags)

        if station_id in gps and station:
            flag_gps_metadata(station_id, station, gps[station_id], global_start, global_end, flags)

    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    coverage = build_coverage(data, stations, flags.flags, global_start, global_end)
    add_technician_recommendation_to_flags(
        flags.flags, coverage, stations, global_start, global_end
    )
    flags.write(output)
    print(f"Checked {len(data)} station file(s) from: {pack}")
    print("\nQUESTION 1 - Data quality decision")
    print(f"Wrote {len(flags.flags)} flag(s) to: {output}")
    print("\nReliable channel coverage (reliable / expected):")
    for row in coverage:
        print(
            f"  {row['station_id']} {row['channel']}: "
            f"{row['reliable_readings']}/{row['expected_readings']} ({row['reliability_pct']}%)"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check weather-station data and write flags.csv in the current directory; print channel coverage and technician priorities."
    )
    parser.add_argument(
        "pack_folder",
        nargs="?",
        help="Path to the unpacked data-pack folder (defaults to a sibling folder named ridgeline_data_pack)",
    )
    args = parser.parse_args()
    pack_folder = args.pack_folder
    if not pack_folder:
        script_folder = Path(__file__).resolve().parent
        search_folders = [script_folder, Path.cwd()]
        named_candidates = [folder / "ridgeline_data_pack" for folder in search_folders]
        pack_folder = next(
            (str(path) for path in named_candidates if (path / "stations.csv").is_file() and (path / "data").is_dir()),
            None,
        )
        if not pack_folder:
            discovered = {
                child.resolve()
                for folder in search_folders
                if folder.is_dir()
                for child in folder.iterdir()
                if child.is_dir() and (child / "stations.csv").is_file() and (child / "data").is_dir()
            }
            if len(discovered) == 1:
                pack_folder = str(next(iter(discovered)))
            elif len(discovered) > 1:
                print(
                    "Error: multiple data packs were found next to the script or in the current folder. "
                    "Pass the pack folder path to choose one.",
                    file=sys.stderr,
                )
                return 2
        if not pack_folder:
            print(
                "Error: no data pack was supplied or discovered. Put one pack folder beside the script/current folder, "
                "or pass its path, for example: python checker.py another_data_pack",
                file=sys.stderr,
            )
            return 2
    try:
        return run(Path(pack_folder), Path.cwd() / "flags.csv")
    except (FileNotFoundError, NotADirectoryError, ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
