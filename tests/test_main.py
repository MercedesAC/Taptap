"""Automated tests for main.py.

Run from the repo root (the folder that contains main.py):
    python -m pytest -v
"""
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main as pipeline  # noqa: E402


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def ev(event_id, event_type="bid_request", ts="2026-09-01T10:00:00Z", **overrides):
    """Build one event dict with sensible defaults."""
    event = {
        "event_id": event_id,
        "event_type": event_type,
        "ts": ts,
        "publisher_id": "pub_001",
        "country": "ES",
        "device": "desktop",
        "creative_id": None,
        "price_micros": None,
        "impression_id": None,
        "ingested_at": "2026-09-01T12:00:00Z",
    }
    event.update(overrides)
    return event


def write_jsonl(path, rows):
    """rows may be dicts (dumped as JSON) or raw strings (written as-is)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


class Workspace:
    """A throw-away repo layout: data/, late-delivery/, out/."""

    def __init__(self, root):
        self.root = root
        self.data = root / "data"
        self.late = root / "late-delivery"
        self.out = root / "out"
        self.data.mkdir()
        self.late.mkdir()
        (self.data / "publishers.csv").write_text(
            "publisher_id,publisher_name,tier\n"
            "pub_001,El Diario Digital,premium\n"
            "pub_002,RadioVoz,standard\n",
            encoding="utf-8",
        )

    def daily(self, date, rows, name=None):
        write_jsonl(self.data / (name or "events_%s.jsonl" % date), rows)

    def late_file(self, name, rows):
        write_jsonl(self.late / name, rows)

    def run(self, *extra):
        code = pipeline.main([
            "--input", str(self.data),
            "--output", str(self.out),
            "--late-dir", str(self.late),
            *extra,
        ])
        assert code == 0
        return self.out

    def metrics(self, date):
        return read_csv(self.out / ("date=%s" % date) / "metrics.csv")

    def rejects(self):
        path = self.out / "_rejects" / "rejects.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def reasons(self):
        return [r["reason"] for r in self.rejects()]


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# 1. timestamp normalization
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value, expected",
    [
        ("1788221478000", utc(2026, 9, 1, 0, 11, 18)),      # epoch ms as string
        (1788221478000, utc(2026, 9, 1, 0, 11, 18)),        # epoch ms as int
        ("1788221478", utc(2026, 9, 1, 0, 11, 18)),         # epoch seconds
        ("2026-09-01T00:20:53Z", utc(2026, 9, 1, 0, 20, 53)),  # ISO with Z
        ("2026-09-01T02:20:53+02:00", utc(2026, 9, 1, 0, 20, 53)),  # ISO with offset
        ("2026-09-01 02:20:53", utc(2026, 9, 1, 0, 20, 53)),  # naive = Madrid (CEST)
        ("  2026-09-01 02:20:53  ", utc(2026, 9, 1, 0, 20, 53)),  # whitespace
        ("2026-01-15 10:00:00", utc(2026, 1, 15, 9, 0, 0)),  # naive in winter (CET)
    ],
)
def test_normalize_ts_valid_inputs_become_utc(value, expected):
    assert pipeline.normalize_ts(value) == expected


@pytest.mark.parametrize(
    "value", [None, "", "   ", "not a date", "2026-13-45 99:99:99", True, [], {}, "nan", float("inf")]
)
def test_normalize_ts_rejects_garbage(value):
    assert pipeline.normalize_ts(value) is None


def test_normalize_ts_output_is_iso_8601_with_z():
    dt = pipeline.normalize_ts("2026-09-01 02:20:53")
    assert pipeline.format_iso_z(dt) == "2026-09-01T00:20:53Z"


def test_naive_timestamp_timezone_can_be_switched_to_utc():
    to_utc = pipeline.parse_tz_spec("UTC")
    assert pipeline.normalize_ts("2026-09-01 02:20:53", to_utc) == utc(2026, 9, 1, 2, 20, 53)


def test_madrid_dst_boundaries():
    # 2026: DST starts Sun 29 Mar 01:00 UTC, ends Sun 25 Oct 01:00 UTC
    assert pipeline.normalize_ts("2026-03-29 01:30:00") == utc(2026, 3, 29, 0, 30)   # still CET
    assert pipeline.normalize_ts("2026-03-29 03:30:00") == utc(2026, 3, 29, 1, 30)   # now CEST
    assert pipeline.normalize_ts("2026-10-25 01:30:00") == utc(2026, 10, 24, 23, 30)  # CEST
    assert pipeline.normalize_ts("2026-10-25 03:30:00") == utc(2026, 10, 25, 2, 30)   # CET


def test_naive_timestamp_near_midnight_moves_to_previous_utc_day(ws):
    # 01:30 Madrid on 1 Sep is 23:30Z on 31 Aug, so it lands in the 08-31 partition.
    # 02:30 Madrid on 1 Sep is 00:30Z on 1 Sep, so it stays in the 09-01 partition.
    ws.daily("2026-09-01", [ev("a", ts="2026-09-01 01:30:00"), ev("b", ts="2026-09-01 02:30:00")])
    ws.run()

    prev_day = ws.metrics("2026-08-31")
    assert [r["hour_utc"] for r in prev_day] == ["23"]
    assert sum(int(r["bid_requests"]) for r in prev_day) == 1

    next_day = ws.metrics("2026-09-01")
    assert [r["hour_utc"] for r in next_day] == ["0"]
    assert sum(int(r["bid_requests"]) for r in next_day) == 1

    assert ws.rejects() == []


# --------------------------------------------------------------------------
# 2. deduplication
# --------------------------------------------------------------------------
def test_dedup_same_event_id_counted_once_within_a_file(ws):
    ws.daily("2026-09-01", [ev("dup"), ev("dup"), ev("other")])
    ws.run()
    rows = ws.metrics("2026-09-01")
    assert sum(int(r["bid_requests"]) for r in rows) == 2
    assert ws.reasons().count("duplicate") == 1


def test_dedup_same_event_id_with_different_timestamp_is_still_a_duplicate(ws):
    ws.daily("2026-09-01", [
        ev("dup", ts="2026-09-01T10:00:00Z", ingested_at="2026-09-01T10:01:00Z"),
        ev("dup", ts="2026-09-01T15:00:00Z", ingested_at="2026-09-01T15:01:00Z"),
    ])
    ws.run()
    rows = ws.metrics("2026-09-01")
    assert len(rows) == 1                      # only one copy survived...
    assert rows[0]["hour_utc"] == "15"         # ...the one ingested last
    assert ws.reasons() == ["duplicate"]


def test_dedup_across_daily_and_late_delivery_files(ws):
    ws.daily("2026-09-01", [ev("e1", ts="2026-09-01T10:00:00Z", ingested_at="2026-09-01T10:01:00Z")])
    ws.late_file("late.jsonl", [ev("e1", ts="2026-09-01T11:00:00Z", ingested_at="2026-09-01T11:05:00Z")])
    ws.run()
    rows = ws.metrics("2026-09-01")
    assert [(r["hour_utc"], r["bid_requests"]) for r in rows] == [("11", "1")]


def test_dedup_tie_on_ingested_at_keeps_first_seen(ws):
    ws.daily("2026-09-01", [
        ev("t", ts="2026-09-01T08:00:00Z"),
        ev("t", ts="2026-09-01T09:00:00Z"),   # same ingested_at as the first
    ])
    ws.run()
    assert [r["hour_utc"] for r in ws.metrics("2026-09-01")] == ["8"]


def test_same_event_in_daily_and_late_file_is_counted_once(ws):
    # a byte-identical redelivery of an earlier-day event, in a later daily file
    # and again in the late-delivery folder
    ws.daily("2026-09-01", [ev("x", ts="2026-08-30T10:00:00Z")])
    ws.late_file("late.jsonl", [ev("x", ts="2026-08-30T10:00:00Z")])
    ws.run()
    rows = ws.metrics("2026-08-30")
    assert sum(int(r["bid_requests"]) for r in rows) == 1
    assert ws.reasons().count("duplicate") == 1


def test_dedup_prefers_valid_copy_over_rejected_copy(ws):
    # the first copy is rejected for a bad price, so it never competes in dedup
    # and the valid copy in the late file must survive
    ws.daily("2026-09-01", [
        ev("x", "impression", ts="2026-08-30T10:00:00Z", price_micros="abc"),
    ])
    ws.late_file("late.jsonl", [
        ev("x", "impression", ts="2026-08-30T10:00:00Z", price_micros=1000),
    ])
    ws.run()
    rows = ws.metrics("2026-08-30")
    assert sum(int(r["impressions"]) for r in rows) == 1
    assert rows[0]["spend_eur"] == "0.001000"
    assert "invalid_price" in ws.reasons()
    assert "duplicate" not in ws.reasons()


# --------------------------------------------------------------------------
# 2b. late events belong to their own UTC date, not to the file they arrive in
# --------------------------------------------------------------------------
def test_late_event_in_daily_file_goes_to_its_own_date_partition(ws):
    # the 09-02 file also contains an event that happened on 09-01
    ws.daily("2026-09-02", [
        ev("on_time", ts="2026-09-02T10:00:00Z"),
        ev("late", ts="2026-09-01T23:30:00Z"),
    ])
    ws.run()
    assert [r["hour_utc"] for r in ws.metrics("2026-09-02")] == ["10"]
    assert [r["hour_utc"] for r in ws.metrics("2026-09-01")] == ["23"]
    assert ws.rejects() == []


# --------------------------------------------------------------------------
# 3. plausibility window [2026-08-25T00:00:00Z, 2026-09-10T00:00:00Z)
# --------------------------------------------------------------------------
# These tests use late-delivery files so they exercise the window rule in
# isolation from the daily-file naming.
@pytest.mark.parametrize(
    "ts, accepted",
    [
        ("2026-08-25T00:00:00Z", True),     # window start is inclusive
        ("2026-08-24T23:59:59Z", False),    # one second before the start
        ("2026-09-09T23:59:59Z", True),     # one second before the end
        ("2026-09-10T00:00:00Z", False),    # window end is exclusive
        ("2020-01-01T00:00:00Z", False),    # far in the past
        ("2030-01-01T00:00:00Z", False),    # far in the future
        ("2026-08-25 02:00:00", True),      # naive Madrid 02:00 = 00:00Z, on the boundary
        ("2026-08-25 01:59:59", False),     # naive Madrid 01:59:59 = 23:59:59Z on 08-24
        ("2026-09-10 02:00:00", False),     # naive Madrid 02:00 on 09-10 = 00:00Z, excluded
    ],
)
def test_plausibility_window_boundaries(ws, ts, accepted):
    ws.late_file("late.jsonl", [ev("w", ts=ts)])
    ws.run()
    rejected = [r for r in ws.rejects() if r["event_id"] == "w"]
    partitions = sorted(p.name for p in ws.out.glob("date=*"))
    if accepted:
        assert rejected == []
        assert len(partitions) == 1
    else:
        assert [r["reason"] for r in rejected] == ["ts_out_of_window"]
        assert partitions == []


def test_out_of_window_event_is_rejected_with_context_and_not_counted(ws):
    bad = ev("old", ts="2026-08-01T10:00:00Z")
    ws.late_file("late.jsonl", [bad, ev("ok", ts="2026-09-01T10:00:00Z")])
    ws.run()

    rows = ws.metrics("2026-09-01")
    assert sum(int(r["bid_requests"]) for r in rows) == 1
    assert not (ws.out / "date=2026-08-01").exists()

    reject = next(r for r in ws.rejects() if r["event_id"] == "old")
    assert reject["reason"] == "ts_out_of_window"
    assert reject["source_file"] == "late-delivery/late.jsonl"
    assert reject["line_no"] == 1
    assert reject["raw"] == json.dumps(bad)


def test_out_of_window_impression_adds_no_spend(ws):
    ws.late_file("late.jsonl", [
        ev("imp_old", "impression", ts="2026-08-01T10:00:00Z", price_micros=5_000_000),
        ev("imp_ok", "impression", ts="2026-09-01T10:00:00Z", price_micros=2_000_000),
    ])
    ws.run()
    rows = ws.metrics("2026-09-01")
    assert len(rows) == 1
    assert rows[0]["impressions"] == "1"
    assert rows[0]["spend_eur"] == "2.000000"


def test_dedup_keeps_in_window_copy_when_other_copy_is_out_of_window(ws):
    ws.late_file("late.jsonl", [
        ev("x", ts="2026-08-01T10:00:00Z"),   # out of window, rejected before dedup
        ev("x", ts="2026-09-01T10:00:00Z"),   # valid copy must survive
    ])
    ws.run()
    assert [r["hour_utc"] for r in ws.metrics("2026-09-01")] == ["10"]
    assert ws.reasons() == ["ts_out_of_window"]


# --------------------------------------------------------------------------
# 4. country normalization
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value, expected",
    [
        ("ES", "ES"), ("FR", "FR"), ("IT", "IT"),
        ("PT", "PT"), ("DE", "DE"), ("GB", "GB"),      # the six markets, unchanged
        ("es", "ES"), ("Fr", "FR"), ("  pt  ", "PT"),  # case and whitespace
        ("Spain", "ES"), ("España", "ES"), ("espana", "ES"),
        ("France", "FR"), ("Italy", "IT"), ("Portugal", "PT"),
        ("Germany", "DE"), ("Deutschland", "DE"),
        ("UK", "GB"), ("uk", "GB"), ("GBR", "GB"),
        ("United Kingdom", "GB"), ("Great Britain", "GB"),
        ("US", "XX"), ("MX", "XX"), ("Narnia", "XX"),   # not our markets
        ("", "XX"), ("   ", "XX"), (None, "XX"),        # missing values
        (34, "XX"), (True, "XX"), ([], "XX"),           # wrong types
    ],
)
def test_normalize_country(value, expected):
    assert pipeline.normalize_country(value) == expected


def test_unknown_and_missing_countries_are_bucketed_as_xx_not_dropped(ws):
    ws.daily("2026-09-01", [
        ev("a", country="es"),
        ev("b", country="Spain"),
        ev("c", country="US"),
        ev("d", country=None),
        ev("e", country=""),
    ])
    ws.run()
    by_country = {r["country"]: r for r in ws.metrics("2026-09-01")}
    assert sorted(by_country) == ["ES", "XX"]
    assert by_country["ES"]["bid_requests"] == "2"    # "es" and "Spain"
    assert by_country["XX"]["bid_requests"] == "3"    # "US", missing and empty
    assert "invalid_country" not in ws.reasons()      # nothing is rejected for country


def test_country_spelling_variants_merge_into_one_row(ws):
    ws.daily("2026-09-01", [
        ev("a", country="UK"),
        ev("b", country="GB"),
        ev("c", country="United Kingdom"),
    ])
    ws.run()
    rows = ws.metrics("2026-09-01")
    assert [(r["country"], r["bid_requests"]) for r in rows] == [("GB", "3")]


def test_country_does_not_affect_impression_spend_or_clicks(ws):
    ws.daily("2026-09-01", [
        ev("i1", "impression", country="Germany", price_micros=1_500_000),
        ev("i2", "impression", country="DE", price_micros="2.5e6"),
        ev("c1", "click", country="deutschland"),
    ])
    ws.run()
    rows = ws.metrics("2026-09-01")
    assert len(rows) == 1
    row = rows[0]
    assert row["country"] == "DE"
    assert (row["impressions"], row["clicks"]) == ("2", "1")
    assert row["spend_eur"] == "4.000000"
    assert row["ctr"] == "0.500000"


# --------------------------------------------------------------------------
# 5. publisher join
# --------------------------------------------------------------------------
def test_unmatched_publisher_is_unknown_but_still_counted(ws):
    ws.daily("2026-09-01", [
        ev("a", publisher_id="pub_001"),
        ev("b", publisher_id="pub_999"),
        ev("c", publisher_id=None),
    ])
    ws.run()
    by_id = {r["publisher_id"]: r for r in ws.metrics("2026-09-01")}
    assert by_id["pub_001"]["publisher_name"] == "El Diario Digital"
    assert by_id["pub_999"]["publisher_name"] == "UNKNOWN"
    assert by_id["UNKNOWN"]["publisher_name"] == "UNKNOWN"
    assert sum(int(r["bid_requests"]) for r in by_id.values()) == 3


def test_missing_publishers_file_does_not_crash(ws):
    (ws.data / "publishers.csv").unlink()
    ws.daily("2026-09-01", [ev("a")])
    ws.run()
    assert ws.metrics("2026-09-01")[0]["publisher_name"] == "UNKNOWN"