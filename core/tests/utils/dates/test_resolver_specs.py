"""Runs every case in specs_en.yaml against the resolver."""

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from rustic_ai.core.utils.dates import DateNotUnderstood, RecurringDate, resolve

SPECS = yaml.safe_load((Path(__file__).parent / "specs_en.yaml").read_text())
OUTCOMES = {"none", "recurring", "error"}


def _cases():
    for group in SPECS:
        for case in group["cases"]:
            if isinstance(case, dict):
                expected = case["expect"]
                expected = expected if isinstance(expected, list) else [expected]
                text, anchor, offset = case["input"], case.get("anchor"), case.get("offset")
            else:
                text, expected, anchor, offset = case[0], case[1:], None, None
            yield pytest.param(
                group, text, [str(value) for value in expected], anchor, offset, id=f"{group['name']}: {text}"
            )


def _wall(value: str, edge: str) -> datetime:
    if len(value) == 10:
        day = date.fromisoformat(value)
        return datetime.combine(day, datetime.min.time()) + (
            timedelta(hours=23, minutes=59, seconds=59) if edge == "end" else timedelta()
        )
    return datetime.fromisoformat(value)


@pytest.mark.parametrize(("group", "text", "expected", "anchor", "offset"), list(_cases()))
def test_spec(group, text, expected, anchor, offset):
    zone = ZoneInfo(group.get("zone", "America/Los_Angeles"))
    now = datetime.fromisoformat(group["now"]).replace(tzinfo=zone)
    anchor_time = datetime.fromisoformat(anchor).replace(tzinfo=zone) if anchor else None
    month_first = group.get("month_first", True)

    def run():
        return resolve(text, now=now, anchor=anchor_time, month_first=month_first)

    if expected[0] in OUTCOMES:
        if expected[0] == "none":
            assert run() is None
        else:
            with pytest.raises(RecurringDate if expected[0] == "recurring" else DateNotUnderstood):
                run()
        return

    span = run()
    assert span is not None
    first, last = (expected[0], expected[0]) if len(expected) == 1 else expected
    actual = (span.start.replace(tzinfo=None), span.end.replace(tzinfo=None))
    assert actual == (_wall(first, "start"), _wall(last, "end"))
    assert span.start.tzinfo is not None and span.end.tzinfo is not None
    if offset:
        sign = -1 if offset.startswith("-") else 1
        hours, minutes = offset[1:].split(":")
        assert span.end.utcoffset() == sign * timedelta(hours=int(hours), minutes=int(minutes))
