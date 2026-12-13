"""Every time in a protocol is aware UTC (rustic-studio agent-state-authority.md, "Times")."""

from datetime import datetime, timedelta, timezone
import time

import pytest

from rustic_ai.core.agents.system.launch import (
    AgentLaunchEvent,
    AgentLaunchFailure,
    AgentLaunchPhase,
    LaunchFailureReason,
)
from rustic_ai.core.guild.agent_ext.mixins.health import (
    HealthCheckRequest,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.utils.utc_time import to_utc, utc_now


@pytest.fixture
def local_zone_utc_minus_7(monkeypatch):
    """Run the test with the process's local zone at UTC-7, the zone of the Dec 11 report."""
    monkeypatch.setenv("TZ", "Etc/GMT+7")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_utc_now_is_aware_utc():
    now = utc_now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    assert abs((now - datetime.now(timezone.utc)).total_seconds()) < 5


def test_to_utc_converts_an_aware_value():
    plus_two = timezone(timedelta(hours=2))
    assert to_utc(datetime(2026, 12, 12, 10, 0, tzinfo=plus_two)) == datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)


def test_to_utc_reads_a_naive_value_as_local_time(local_zone_utc_minus_7):
    converted = to_utc(datetime(2026, 12, 12, 10, 0))
    assert converted == datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)


def test_models_hold_aware_utc_times_and_keep_naive_ones(local_zone_utc_minus_7):
    # A failure stored before the change holds a naive local time; it is kept, and converted.
    stored = AgentLaunchFailure.model_validate(
        {"launch_id": "L1", "reason": "exec_failed", "terminal": True, "at": "2026-12-11T10:00:00"}
    )
    assert stored.at == datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)

    for model in (
        AgentLaunchFailure(launch_id="L1", reason=LaunchFailureReason.EXEC_FAILED, terminal=True),
        AgentLaunchEvent(guild_id="g", agent_id="a", launch_id="L1", phase=AgentLaunchPhase.STARTED),
        HealthCheckRequest(),
        Heartbeat(checktime=utc_now(), checkstatus=HeartbeatStatus.OK),
    ):
        for name in ("at", "checktime", "responsetime"):
            value = getattr(model, name, None)
            if value is not None:
                assert value.utcoffset() == timedelta(0), f"{type(model).__name__}.{name} is {value!r}"
                assert "+00:00" in model.model_dump(mode="json")[name]


def test_a_naive_and_an_aware_checktime_both_compare(local_zone_utc_minus_7):
    naive = HealthCheckRequest.model_validate({"checktime": datetime.now().isoformat()})
    aware = HealthCheckRequest.model_validate({"checktime": utc_now().isoformat()})
    assert abs((utc_now() - naive.checktime).total_seconds()) < 5
    assert abs((utc_now() - aware.checktime).total_seconds()) < 5
