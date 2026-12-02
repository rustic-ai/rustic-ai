from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from rustic_ai.core.utils.local_dates import resolve_local_time

PACIFIC = ZoneInfo("America/Los_Angeles")
# Tuesday 1 December 2026, 3:57 PM Pacific: UTC is already Wednesday.
NOW = datetime(2026, 12, 1, 15, 57, 12, tzinfo=PACIFIC)


def resolve(text, now=NOW, end_of_day=False):
    result = resolve_local_time(text, now=now, end_of_day=end_of_day)
    return result.isoformat() if result else None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("today", "2026-12-01T00:00:00-08:00"),
        ("tonight", "2026-12-01T00:00:00-08:00"),
        ("tomorrow", "2026-12-02T00:00:00-08:00"),
        ("day after tomorrow", "2026-12-03T00:00:00-08:00"),
        ("friday", "2026-12-04T00:00:00-08:00"),
        ("by Friday", "2026-12-04T00:00:00-08:00"),
        ("fri", "2026-12-04T00:00:00-08:00"),
        ("this friday", "2026-12-04T00:00:00-08:00"),
        ("next friday", "2026-12-04T00:00:00-08:00"),
        ("tuesday", "2026-12-01T00:00:00-08:00"),
        ("next tuesday", "2026-12-08T00:00:00-08:00"),
        ("monday", "2026-12-07T00:00:00-08:00"),
        ("in 3 days", "2026-12-04T00:00:00-08:00"),
        ("in a week", "2026-12-08T00:00:00-08:00"),
        ("in two weeks", "2026-12-15T00:00:00-08:00"),
        ("next week", "2026-12-08T00:00:00-08:00"),
    ],
)
def test_day_words(text, expected):
    assert resolve(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("tomorrow 5pm", "2026-12-02T17:00:00-08:00"),
        ("friday at 5:30 pm", "2026-12-04T17:30:00-08:00"),
        ("due tomorrow at 9 a.m.", "2026-12-02T09:00:00-08:00"),
        ("monday 17:00", "2026-12-07T17:00:00-08:00"),
        ("12am tomorrow", "2026-12-02T00:00:00-08:00"),
        ("12pm", "2026-12-01T12:00:00-08:00"),
        ("friday noon", "2026-12-04T12:00:00-08:00"),
        ("now", "2026-12-01T15:57:12-08:00"),
    ],
)
def test_times(text, expected):
    assert resolve(text) == expected


def test_a_deadline_without_a_time_is_the_end_of_that_day():
    assert resolve("friday", end_of_day=True) == "2026-12-04T23:59:59-08:00"
    assert resolve("friday 5pm", end_of_day=True) == "2026-12-04T17:00:00-08:00"


def test_words_inside_a_model_placeholder_still_resolve():
    assert resolve("2026-12-{next friday}") == "2026-12-04T00:00:00-08:00"


def test_month_and_year_ends():
    new_years_eve = datetime(2026, 12, 31, 20, 0, tzinfo=PACIFIC)  # a Thursday
    assert resolve("tomorrow", now=new_years_eve) == "2027-01-01T00:00:00-08:00"
    assert resolve("friday", now=new_years_eve) == "2027-01-01T00:00:00-08:00"
    end_of_november = datetime(2026, 11, 30, 9, 0, tzinfo=PACIFIC)  # a Monday
    assert resolve("friday", now=end_of_november) == "2026-12-04T00:00:00-08:00"


def test_daylight_saving_uses_the_offset_of_the_resolved_day():
    before_switch = datetime(2027, 3, 12, 10, 0, tzinfo=PACIFIC)  # Friday; clocks go forward on Sunday the 14th
    assert resolve("monday 9am", now=before_switch) == "2027-03-15T09:00:00-07:00"


def test_without_a_zone_the_system_zone_is_used():
    result = resolve_local_time("tomorrow 5pm", now=datetime(2026, 12, 1, 15, 57))
    assert result is not None
    assert result.tzinfo is not None
    assert (result.year, result.month, result.day, result.hour) == (2026, 12, 2, 17)


@pytest.mark.parametrize("text", ["whenever", "soon", "", "month end", "sometime next month"])
def test_unknown_words_resolve_to_nothing(text):
    assert resolve(text) is None
