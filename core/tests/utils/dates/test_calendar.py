from datetime import date, datetime
from zoneinfo import ZoneInfo

from rustic_ai.core.utils.dates import calendar as cal


def test_add_months_keeps_the_day_where_the_month_allows():
    assert cal.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert cal.add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert cal.add_months(date(2026, 12, 15), 1) == date(2027, 1, 15)
    assert cal.add_months(date(2027, 1, 15), -1) == date(2026, 12, 15)


def test_next_weekday_counts_today_unless_skipped():
    wednesday = date(2026, 12, 2)
    assert cal.next_weekday(wednesday, 2) == wednesday
    assert cal.next_weekday(wednesday, 2, skip_today=True) == date(2026, 12, 9)
    assert cal.next_weekday(wednesday, 4) == date(2026, 12, 4)
    assert cal.previous_weekday(wednesday, 2) == date(2026, 11, 25)


def test_next_date_and_month_day_never_land_in_the_past():
    today = date(2026, 12, 2)
    assert cal.next_date(today, 12, 1) == date(2027, 12, 1)
    assert cal.next_date(today, 2, 29) == date(2028, 2, 29)
    assert cal.next_month_day(today, 1) == date(2027, 1, 1)
    assert cal.next_month_day(date(2027, 1, 31), 30) == date(2027, 3, 30)


def test_spans_cover_whole_days():
    span = cal.days_span(date(2026, 12, 5), date(2026, 12, 6))
    assert span.start == datetime(2026, 12, 5, 0, 0)
    assert span.end == datetime(2026, 12, 6, 23, 59, 59)


def test_localize_uses_the_offset_of_that_day():
    zone = ZoneInfo("America/Los_Angeles")
    assert cal.localize(datetime(2027, 3, 13, 9), zone).utcoffset().total_seconds() == -8 * 3600
    assert cal.localize(datetime(2027, 3, 15, 9), zone).utcoffset().total_seconds() == -7 * 3600
    assert cal.localize(datetime(2027, 3, 15, 9), None).tzinfo is not None


def test_floating_phrases_are_marked():
    from datetime import datetime as dt
    from zoneinfo import ZoneInfo as zi

    from rustic_ai.core.utils.dates import resolve

    now = dt(2026, 12, 2, 13, 20, tzinfo=zi("America/Los_Angeles"))
    assert resolve("friday", now=now).floating
    assert resolve("Dec 15 3pm", now=now).floating
    assert resolve("christmas", now=now).floating
    assert not resolve("tomorrow", now=now).floating
    assert not resolve("in 3 days", now=now).floating
    assert not resolve("end of month", now=now).floating
