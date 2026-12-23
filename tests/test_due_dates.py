import logging
from datetime import date, datetime, timezone

import pytest

import due_dates
from due_dates import compute_due_bucket, parse_due_date, today_in_timezone

TODAY = date(2026, 1, 15)


@pytest.mark.parametrize("due_date,expected", [
    (date(2026, 1, 1), "today"),    # long overdue
    (date(2026, 1, 14), "today"),   # overdue by a day
    (date(2026, 1, 15), "today"),   # today
    (date(2026, 1, 16), "tomorrow"),
    (date(2026, 1, 17), "this_week"),  # today + 2
    (date(2026, 1, 22), "this_week"),  # today + 7 (inclusive boundary)
    (date(2026, 1, 23), "other"),      # today + 8
    (date(2027, 1, 15), "other"),
    (None, "other"),
])
def test_compute_due_bucket_boundaries(due_date, expected):
    assert compute_due_bucket(due_date, TODAY) == expected


def test_compute_due_bucket_accepts_datetime():
    assert compute_due_bucket(datetime(2026, 1, 16, 9, 30), TODAY) == "tomorrow"


@pytest.mark.parametrize("value,expected", [
    ("2026-01-15", date(2026, 1, 15)),
    (" 2026-02-29 ", None),       # 2026 is not a leap year -> invalid
    ("2024-02-29", date(2024, 2, 29)),
    (None, None),
    ("", None),
    ("   ", None),
    (date(2026, 1, 15), date(2026, 1, 15)),
    (datetime(2026, 1, 15, 12, 0), date(2026, 1, 15)),
])
def test_parse_due_date_valid(value, expected):
    assert parse_due_date(value) == expected


@pytest.mark.parametrize("value", [
    "2026-13-01", "2026-00-10", "2026-02-30", "tomorrow", "next Friday",
    "15/01/2026", "2026/01/15", "2026-1-5", "null", "2026-01-15T10:00:00",
    12345, 20260115, ["2026-01-15"], {"date": "2026-01-15"}, True,
])
def test_parse_due_date_invalid_is_null_and_logged(value, caplog):
    with caplog.at_level(logging.WARNING, logger="due_dates"):
        assert parse_due_date(value) is None
    assert "Invalid due_date" in caplog.text


def test_today_timezone_edges():
    # 02:00 UTC on Jan 15 is still Jan 14 evening in Chicago (UTC-6),
    # but already Jan 15 afternoon in Auckland (UTC+13).
    now = datetime(2026, 1, 15, 2, 0, tzinfo=timezone.utc)
    assert today_in_timezone("America/Chicago", now) == date(2026, 1, 14)
    assert today_in_timezone("UTC", now) == date(2026, 1, 15)
    assert today_in_timezone("Pacific/Auckland", now) == date(2026, 1, 15)

    # 11:00 UTC Jan 15 is midnight Jan 16 in Auckland.
    now2 = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)
    assert today_in_timezone("Pacific/Auckland", now2) == date(2026, 1, 16)
    assert today_in_timezone("UTC", now2) == date(2026, 1, 15)


def test_today_timezone_dst_edge():
    # US spring-forward 2026: clocks jump 02:00 -> 03:00 on Mar 8 in
    # America/New_York. 06:30 UTC is 01:30 EST Mar 8; 07:30 UTC is 03:30 EDT Mar 8.
    before = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)
    after = datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)
    assert today_in_timezone("America/New_York", before) == date(2026, 3, 8)
    assert today_in_timezone("America/New_York", after) == date(2026, 3, 8)
    # ...while in Los Angeles both instants are still Mar 7 (before/after
    # midnight PST/PDT respectively).
    evening = datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)
    assert today_in_timezone("America/Los_Angeles", evening) == date(2026, 3, 7)


def test_today_unknown_timezone_raises():
    with pytest.raises(ValueError, match="Unknown TIMEZONE"):
        today_in_timezone("Not/AZone", datetime.now(timezone.utc))


def test_today_naive_now_raises():
    with pytest.raises(ValueError):
        today_in_timezone("UTC", datetime(2026, 1, 15, 2, 0))


def test_get_timezone_default_from_config(monkeypatch):
    monkeypatch.setattr("config.Config.TIMEZONE", "America/Chicago")
    assert str(due_dates.get_timezone()) == "America/Chicago"
