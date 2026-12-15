#!/usr/bin/env python3
"""Clean daily event JSONL files and aggregate them into hourly metrics CSVs.

Usage:
    python main.py --input data --output out

Relative paths are resolved against the folder that contains main.py:

    main.py
    data/             events_YYYY-MM-DD.jsonl ... and publishers.csv
    late-delivery/    late-arriving *.jsonl event files (optional)
    out/date=YYYY-MM-DD/metrics.csv
    out/_rejects/rejects.jsonl   one JSON object per rejected row
    out/_summary.json            run totals and business metrics

Events are partitioned by their own UTC timestamp, not by the file they
arrived in, so a late event inside a daily file lands in its own date.

Standard library only. Python 3.7+.
"""
import argparse
import csv
import json
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from pathlib import Path

getcontext().prec = 60

ROOT = Path(__file__).resolve().parent

UNKNOWN = "UNKNOWN"
EVENT_TYPES = ("bid_request", "impression", "click")
METRICS_HEADER = [
    "date_utc", "hour_utc", "country", "publisher_id", "publisher_name",
    "bid_requests", "impressions", "clicks", "ctr", "spend_eur",
]
REJECT_HEADER = ["source_file", "line_no", "event_id", "reason", "detail", "raw"]

EVENT_FILE_RE = re.compile(r"^(?:events_)?(\d{4}-\d{2}-\d{2})\.jsonl$", re.I)
LATE_FILE_RE = re.compile(r"\.jsonl$", re.I)
PARTITION_RE = re.compile(r"^date=\d{4}-\d{2}-\d{2}$")
NUMERIC_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
INTEGER_RE = re.compile(r"^[+-]?\d+$")

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MIN_DT = datetime.min.replace(tzinfo=timezone.utc)
MIN_YEAR, MAX_YEAR = 2000, 2100  # timestamps outside this range are garbage
SIX_PLACES = Decimal("0.000001")

# Plausibility window from the brief: [2026-08-25T00:00:00Z, 2026-09-10T00:00:00Z)
WINDOW_START = datetime(2026, 8, 25, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 9, 10, tzinfo=timezone.utc)

# Markets we operate in. Everything else (including missing) becomes "XX".
MARKETS = {"ES", "FR", "IT", "PT", "DE", "GB"}
OTHER_MARKET = "XX"
# Spelling variants, keyed by casefolded text. Check the real data with a
# Counter over the raw `country` values and extend this list if needed.
COUNTRY_ALIASES = {
    "spain": "ES", "españa": "ES", "espana": "ES", "esp": "ES",
    "france": "FR", "francia": "FR", "fra": "FR",
    "italy": "IT", "italia": "IT", "ita": "IT",
    "portugal": "PT", "prt": "PT", "por": "PT",
    "germany": "DE", "deutschland": "DE", "alemania": "DE", "deu": "DE", "ger": "DE",
    "uk": "GB", "gbr": "GB", "united kingdom": "GB", "great britain": "GB",
    "england": "GB",
}


def warn(message):
    print("warning: " + message, file=sys.stderr)


# --------------------------------------------------------------------------
# Timestamps
# --------------------------------------------------------------------------
def _last_sunday(year, month):
    """Midnight of the last Sunday of a 31-day month (March or October)."""
    d = datetime(year, month, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def madrid_to_utc(naive):
    """Convert a naive Europe/Madrid wall-clock time to a naive UTC time.

    CEST (UTC+2) runs from 01:00 UTC on the last Sunday of March to 01:00 UTC
    on the last Sunday of October; otherwise CET (UTC+1). Ambiguous times in
    the autumn hour resolve to the first occurrence, so results are stable.
    """
    start = _last_sunday(naive.year, 3) + timedelta(hours=1)
    end = _last_sunday(naive.year, 10) + timedelta(hours=1)
    candidate = naive - timedelta(hours=2)
    if start <= candidate < end:
        return candidate
    return naive - timedelta(hours=1)


def parse_tz_spec(spec):
    """Return a function mapping a naive local datetime to a naive UTC one."""
    text = str(spec).strip()
    low = text.lower()
    if low in ("utc", "z", "gmt"):
        return lambda naive: naive
    if low in ("europe/madrid", "madrid"):
        return madrid_to_utc
    match = re.match(r"^([+-])(\d{1,2}):?(\d{2})?$", text)
    if match:
        offset = timedelta(hours=int(match.group(2)), minutes=int(match.group(3) or 0))
        if match.group(1) == "-":
            offset = -offset
        return lambda naive: naive - offset
    raise argparse.ArgumentTypeError(
        "expected UTC, Europe/Madrid or a fixed offset like +02:00, got %r" % spec
    )


def _from_epoch(number):
    """Epoch seconds, milliseconds, microseconds or nanoseconds -> UTC datetime."""
    size = abs(number)
    if size < 1e11:
        delta = timedelta(seconds=number)
    elif size < 1e14:
        delta = timedelta(milliseconds=number)
    elif size < 1e17:
        delta = timedelta(microseconds=number)
    else:
        delta = timedelta(microseconds=number / 1000)
    return EPOCH + delta


def _parse_iso(text):
    candidate = text[:-1] + "+00:00" if text[-1] in "Zz" else text
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y/%m/%d %H:%M:%S",
    ):
        try:
            return datetime.strptime(candidate, fmt)
        except ValueError:
            continue
    return None


def _normalize(value, naive_to_utc):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _from_epoch(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if NUMERIC_RE.match(text):
        number = int(text) if INTEGER_RE.match(text) else float(text)
        return _from_epoch(number)
    parsed = _parse_iso(text)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return naive_to_utc(parsed).replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_ts(value, naive_to_utc=madrid_to_utc):
    """Return a timezone-aware UTC datetime, or None if the value is unusable.

    Accepts epoch numbers/strings (s, ms, us, ns), ISO-8601 with Z or an
    offset, and naive "YYYY-MM-DD HH:MM:SS" strings (interpreted via
    naive_to_utc).
    """
    try:
        result = _normalize(value, naive_to_utc)
    except (ValueError, OverflowError, OSError, TypeError):
        return None
    if result is None or not (MIN_YEAR <= result.year < MAX_YEAR):
        return None
    return result


def format_iso_z(dt):
    """2026-09-01T00:20:53Z"""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Country
# --------------------------------------------------------------------------
def normalize_country(value):
    """Map a raw country value to ES/FR/IT/PT/DE/GB, or XX for anything else."""
    if not isinstance(value, str):
        return OTHER_MARKET
    text = value.strip()
    if text.upper() in MARKETS:
        return text.upper()
    return COUNTRY_ALIASES.get(text.casefold(), OTHER_MARKET)


# --------------------------------------------------------------------------
# Price
# --------------------------------------------------------------------------
def parse_price(value):
    """Return price_micros as a finite Decimal, or None if it cannot be parsed.

    Accepts ints, floats and strings, including scientific notation.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or "_" in text:
            return None
    else:
        text = str(value)
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number.adjusted() > 24:
        return None
    return number


# --------------------------------------------------------------------------
# Row cleaning
# --------------------------------------------------------------------------
def clean_event(obj, naive_to_utc):
    """Validate one decoded JSON object.

    Returns (record, None) when valid, or (None, (event_id, reason, detail)).
    """
    event_id = obj.get("event_id")
    if isinstance(event_id, (int, float)) and not isinstance(event_id, bool):
        event_id = str(event_id)
    if not isinstance(event_id, str) or not event_id.strip():
        return None, ("", "missing_event_id", "")
    event_id = event_id.strip()

    raw_type = obj.get("event_type")
    event_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    if event_type not in EVENT_TYPES:
        return None, (event_id, "unknown_event_type", repr(raw_type))

    ts = normalize_ts(obj.get("ts"), naive_to_utc)
    if ts is None:
        return None, (event_id, "invalid_ts", repr(obj.get("ts")))
    if not (WINDOW_START <= ts < WINDOW_END):
        return None, (event_id, "ts_out_of_window", repr(obj.get("ts")))

    price = None
    if event_type == "impression":  # bid requests and clicks ignore the price
        price = parse_price(obj.get("price_micros"))
        if price is None:
            return None, (event_id, "invalid_price", repr(obj.get("price_micros")))
        if price <= 0:
            return None, (event_id, "non_positive_price", repr(obj.get("price_micros")))

    country = normalize_country(obj.get("country"))
    publisher_id = str(obj.get("publisher_id") or "").strip() or UNKNOWN
    ingested = normalize_ts(obj.get("ingested_at"), lambda naive: naive) or MIN_DT

    return {
        "event_id": event_id,
        "event_type": event_type,
        "ts": ts,
        "country": country,
        "publisher_id": publisher_id,
        "price": price,
        "ingested": ingested,
    }, None


def make_reject(source, line_no, event_id, reason, detail, raw):
    return (source, line_no, event_id, reason, detail, raw)


def read_event_file(path, label, naive_to_utc, rejects):
    """Read one JSONL file and return its valid records (in line order).

    Events are partitioned by their own timestamp, not by the file they
    arrived in, so late events inside a daily file are kept.
    """
    records = []
    try:
        handle = open(path, "r", encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        warn("cannot open %s: %s" % (label, exc))
        rejects.append(make_reject(label, 0, "", "unreadable_file", str(exc), ""))
        return records

    try:
        with handle:
            for line_no, line in enumerate(handle, 1):
                raw = line.strip()
                if not raw:
                    rejects.append(make_reject(label, line_no, "", "empty_line", "", ""))
                    continue
                try:
                    obj = json.loads(raw)
                except (ValueError, RecursionError):
                    rejects.append(make_reject(label, line_no, "", "invalid_json", "", raw))
                    continue
                if not isinstance(obj, dict):
                    rejects.append(make_reject(label, line_no, "", "not_an_object", "", raw))
                    continue
                try:
                    record, error = clean_event(obj, naive_to_utc)
                except Exception as exc:  # safety net: never crash on a bad row
                    rejects.append(make_reject(
                        label, line_no, "", "unexpected_error", type(exc).__name__, raw))
                    continue
                if error is not None:
                    rejects.append(make_reject(label, line_no, error[0], error[1], error[2], raw))
                    continue
                record["source"] = label
                record["line_no"] = line_no
                record["raw"] = raw
                records.append(record)
    except OSError as exc:
        warn("error while reading %s: %s" % (label, exc))
        rejects.append(make_reject(label, 0, "", "unreadable_file", str(exc), ""))
    return records


def dedupe(records, rejects):
    """Keep one row per event_id: the latest ingested_at, else the first seen."""
    kept = {}
    for record in records:
        current = kept.get(record["event_id"])
        if current is None:
            kept[record["event_id"]] = record
            continue
        if record["ingested"] > current["ingested"]:
            winner, loser = record, current
        else:
            winner, loser = current, record
        kept[record["event_id"]] = winner
        rejects.append(make_reject(
            loser["source"], loser["line_no"], loser["event_id"], "duplicate",
            "kept %s:%d" % (winner["source"], winner["line_no"]), loser["raw"]))
    return list(kept.values())


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------
def load_publishers(path):
    """publisher_id (casefolded) -> (publisher_id, publisher_name)."""
    publishers = {}
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            for row in csv.DictReader(handle):
                clean = {}
                for key, value in row.items():
                    if key is None:
                        continue
                    clean[key.strip().lower()] = value.strip() if isinstance(value, str) else ""
                publisher_id = clean.get("publisher_id", "")
                if publisher_id:
                    publishers.setdefault(
                        publisher_id.casefold(),
                        (publisher_id, clean.get("publisher_name") or UNKNOWN))
    except (OSError, csv.Error) as exc:
        warn("cannot fully read %s (%s); unmatched publishers become %s" % (path, exc, UNKNOWN))
    return publishers


def discover_files(directory, dated, label_prefix, rejects):
    """List (path, label, file_date) for event files, sorted deterministically.

    The file date is only used to order files (so dedup ties resolve the same
    way on every run); it never decides which partition an event lands in.

    Files with unexpected names (e.g. events_2026-09-01.jso) are skipped with a
    warning and noted in the rejects file.
    """
    found = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        name = path.name
        if not path.is_file() or name.startswith(".") or name.lower() == "publishers.csv":
            continue
        label = label_prefix + name
        if dated:
            match = EVENT_FILE_RE.match(name)
            file_date = None
            if match:
                try:
                    file_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
                except ValueError:
                    file_date = None
            if file_date is None:
                warn("skipping %s: name does not match events_YYYY-MM-DD.jsonl" % label)
                rejects.append(make_reject(label, 0, "", "unrecognized_filename", "", ""))
                continue
            found.append((file_date, name, path, label))
        else:
            if not LATE_FILE_RE.search(name):
                warn("skipping %s: not a .jsonl file" % label)
                rejects.append(make_reject(label, 0, "", "unrecognized_filename", "", ""))
                continue
            found.append((None, name, path, label))
    if dated:
        found.sort(key=lambda item: (item[0], item[1]))
    return [(path, label, file_date) for file_date, _, path, label in found]


# --------------------------------------------------------------------------
# Aggregation and output
# --------------------------------------------------------------------------
def aggregate(records, publishers):
    totals = {}
    for record in records:
        found = publishers.get(record["publisher_id"].casefold())
        publisher_id, publisher_name = found if found else (record["publisher_id"], UNKNOWN)
        ts = record["ts"]
        key = (ts.strftime("%Y-%m-%d"), ts.hour, record["country"], publisher_id, publisher_name)
        bucket = totals.setdefault(key, [0, 0, 0, Decimal(0)])
        if record["event_type"] == "bid_request":
            bucket[0] += 1
        elif record["event_type"] == "impression":
            bucket[1] += 1
            bucket[3] += record["price"]
        else:
            bucket[2] += 1
    return totals


def ctr_and_spend(imps, clicks, micros):
    """Return (ctr, spend_eur) as strings with 6 decimals."""
    ctr = Decimal(clicks) / Decimal(imps) if imps else Decimal(0)
    spend = micros.scaleb(-6)
    return (
        format(ctr.quantize(SIX_PLACES, rounding=ROUND_HALF_UP), "f"),
        format(spend.quantize(SIX_PLACES, rounding=ROUND_HALF_UP), "f"),
    )


def metrics_rows(totals):
    rows = {}
    for key in sorted(totals):
        date_utc, hour, country, publisher_id, publisher_name = key
        bids, imps, clicks, micros = totals[key]
        ctr, spend = ctr_and_spend(imps, clicks, micros)
        rows.setdefault(date_utc, []).append([
            date_utc, hour, country, publisher_id, publisher_name,
            bids, imps, clicks, ctr, spend,
        ])
    return rows


def metric_block(bucket):
    bids, imps, clicks, micros = bucket
    ctr, spend = ctr_and_spend(imps, clicks, micros)
    return {"bid_requests": bids, "impressions": imps, "clicks": clicks,
            "ctr": ctr, "spend_eur": spend}


def build_summary(totals, accepted, rejects):
    """Run-level summary. Contains nothing machine- or time-specific."""
    grand = [0, 0, 0, Decimal(0)]
    per_date = {}
    for key in sorted(totals):
        day = per_date.setdefault(key[0], [0, 0, 0, Decimal(0)])
        for i in range(4):
            day[i] += totals[key][i]
            grand[i] += totals[key][i]
    reasons = {}
    for reject in rejects:
        reasons[reject[3]] = reasons.get(reject[3], 0) + 1
    return {
        "totals": metric_block(grand),
        "by_date": {date: metric_block(per_date[date]) for date in sorted(per_date)},
        "events_accepted": accepted,
        "rows_rejected": sum(1 for r in rejects if r[1] > 0),
        "files_skipped": sum(1 for r in rejects if r[1] == 0),
        "rejects_by_reason": dict(sorted(reasons.items())),
    }


def write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def write_jsonl(path, header, rows):
    """One JSON object per line, keys sorted so the bytes are stable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        for row in rows:
            handle.write(json.dumps(dict(zip(header, row)), sort_keys=True) + "\n")


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")


def clear_previous_output(out_dir):
    """Remove stale date=YYYY-MM-DD partitions so a rerun is fully reproducible."""
    if not out_dir.is_dir():
        return
    for child in out_dir.iterdir():
        if child.is_dir() and PARTITION_RE.match(child.name):
            shutil.rmtree(child)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def resolve(path_text):
    path = Path(path_text).expanduser()
    return path if path.is_absolute() else ROOT / path


def build_parser():
    parser = argparse.ArgumentParser(
        description="Clean daily event JSONL files and write hourly metrics CSVs.")
    parser.add_argument("--input", default="data",
                        help="folder with events_YYYY-MM-DD.jsonl and publishers.csv (default: data)")
    parser.add_argument("--output", default="out",
                        help="output folder (default: out)")
    parser.add_argument("--late-dir", default="late-delivery",
                        help="folder with late-arriving *.jsonl files (default: late-delivery)")
    parser.add_argument("--naive-tz", default="Europe/Madrid", type=parse_tz_spec,
                        help="how to read timestamps without a timezone: UTC, Europe/Madrid "
                             "or a fixed offset such as +02:00 (default: Europe/Madrid)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    in_dir = resolve(args.input)
    late_dir = resolve(args.late_dir)
    out_dir = resolve(args.output)

    if not in_dir.is_dir():
        print("error: input folder not found: %s" % in_dir, file=sys.stderr)
        return 2
    if out_dir.resolve() in (in_dir.resolve(), late_dir.resolve(), ROOT):
        print("error: --output must be a separate folder from the inputs", file=sys.stderr)
        return 2
    if not late_dir.is_dir():
        warn("late-delivery folder not found (%s); continuing without it" % late_dir)

    rejects = []
    publishers = load_publishers(in_dir / "publishers.csv")

    files = discover_files(in_dir, True, "", rejects)
    files += discover_files(late_dir, False, "late-delivery/", rejects)

    records = []
    for path, label, _file_date in files:
        records.extend(read_event_file(path, label, args.naive_tz, rejects))
    records = dedupe(records, rejects)

    totals = aggregate(records, publishers)
    rows_by_date = metrics_rows(totals)

    clear_previous_output(out_dir)
    for date_utc, rows in sorted(rows_by_date.items()):
        write_csv(out_dir / ("date=" + date_utc) / "metrics.csv", METRICS_HEADER, rows)
    write_jsonl(out_dir / "_rejects" / "rejects.jsonl", REJECT_HEADER, sorted(rejects))
    write_json(out_dir / "_summary.json", build_summary(totals, len(records), rejects))

    print("accepted=%d rejected=%d partitions=%d output=%s"
          % (len(records), len(rejects), len(rows_by_date), out_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())