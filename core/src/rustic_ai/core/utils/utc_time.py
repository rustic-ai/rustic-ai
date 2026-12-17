"""Times in protocols are aware UTC.

Launch events, failures, heartbeats and health checks carry timezone-aware UTC times, and a naive
time is never sent. A naive time received from an older sender, or stored before this rule, is read
as the local time it was made in and converted, so it is kept and compares with aware ones.
"""

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator


def to_utc(value: datetime) -> datetime:
    """The same instant as aware UTC. A naive value is read as local time."""
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.astimezone()  # attaches the local zone
    return value.astimezone(timezone.utc)


def utc_now() -> datetime:
    """The current time, aware UTC."""
    return datetime.now(timezone.utc)


UtcDatetime = Annotated[datetime, AfterValidator(to_utc)]
"""A datetime field held as aware UTC; a naive input is read as local time and converted."""
