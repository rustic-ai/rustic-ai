"""Fast checks of the todo task model and how the agent saves tasks."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rustic_ai.core.agents.planners.todolist_agent import (
    ListTasksResponse,
    Task,
    TodoListAgent,
    apply_task_update,
    build_task,
    parse_task_time,
)
from rustic_ai.core.state.models import StateOwner, StateUpdateFormat


def test_times_with_and_without_a_zone_compare():
    assert parse_task_time("2026-12-01") < parse_task_time("2026-12-01T02:29:14.918Z")
    assert parse_task_time("2026-12-01T10:00:00") == parse_task_time("2026-12-01T10:00:00+00:00")


@pytest.mark.parametrize(
    ("start_time", "deadline"),
    [
        ("2026-12-01T02:29:14.918Z", "2026-12-02"),
        ("2026-12-01T10:00:00", "2026-12-02T09:00:00-07:00"),
    ],
)
def test_a_later_deadline_is_accepted_whatever_the_zones(start_time, deadline):
    task = build_task({"todo": "Buy milk", "start_time": start_time, "deadline": deadline})
    assert parse_task_time(task.deadline) > parse_task_time(task.start_time)


def test_a_date_alone_is_a_whole_local_day():
    task = build_task({"todo": "Renew domain", "start_time": "2027-01-09", "deadline": "2027-01-10"})
    start, deadline = datetime.fromisoformat(task.start_time), datetime.fromisoformat(task.deadline)
    assert (start.date().isoformat(), start.hour, start.minute) == ("2027-01-09", 0, 0)
    assert (deadline.date().isoformat(), deadline.hour, deadline.minute, deadline.second) == ("2027-01-10", 23, 59, 59)
    assert deadline.utcoffset() == datetime(2027, 1, 10, 12).astimezone().utcoffset()


def test_an_earlier_deadline_is_rejected_with_a_readable_reason():
    with pytest.raises(ValueError) as err:
        build_task({"todo": "Buy milk", "start_time": "2026-12-02", "deadline": "2026-12-01T00:00:00Z"})
    assert str(err.value) == "The deadline must be after the start time."


def test_an_unreadable_date_is_rejected_with_a_readable_reason():
    with pytest.raises(ValueError) as err:
        build_task({"todo": "Buy milk", "start_time": "whenever-ish"})
    assert str(err.value) == (
        "I couldn't read 'whenever-ish' as a date. Try friday, Dec 15, tomorrow 5pm or in 3 days."
    )


def test_a_deadline_takes_the_end_of_the_day_and_a_start_the_beginning():
    task = build_task({"todo": "Buy milk", "start_time": "tomorrow morning", "deadline": "friday"})
    deadline = parse_task_time(task.deadline)
    assert deadline.tzinfo is not None
    assert deadline.weekday() == 4
    assert (deadline.hour, deadline.minute, deadline.second) == (23, 59, 59)
    assert 0 <= (deadline.date() - datetime.now().date()).days < 7
    start = parse_task_time(task.start_time)
    assert start.date() == (datetime.now() + timedelta(days=1)).date()
    assert (start.hour, start.minute) == (8, 0)


def test_a_deadline_with_a_time_keeps_it():
    task = build_task({"todo": "Buy milk", "deadline": "tomorrow 5pm"})
    deadline = parse_task_time(task.deadline)
    assert deadline.date() == (datetime.now() + timedelta(days=1)).date()
    assert (deadline.hour, deadline.minute) == (17, 0)


def test_vague_words_leave_no_deadline_and_start_now():
    task = build_task({"todo": "Fix the login bug", "start_time": "asap", "deadline": "no rush"})
    assert task.deadline is None
    assert abs((parse_task_time(task.start_time) - datetime.now().astimezone()).total_seconds()) < 5


def test_repeating_dates_are_rejected():
    with pytest.raises(ValueError) as err:
        build_task({"todo": "Water plants", "deadline": "every friday"})
    assert str(err.value) == "Repeating dates like 'every friday' aren't supported yet. Give one date, like friday."


def test_a_deadline_that_has_passed_is_rejected():
    with pytest.raises(ValueError) as err:
        build_task({"todo": "Buy milk", "deadline": "yesterday"})
    assert str(err.value) == "The deadline 'yesterday' has already passed."


def test_a_deadline_is_read_from_a_later_start():
    start = datetime.now() + timedelta(days=8)
    task = build_task({"todo": "Ship it", "start_time": start.date().isoformat(), "deadline": "friday"})
    deadline = parse_task_time(task.deadline)
    assert deadline.weekday() == 4
    assert 0 <= (deadline.date() - start.date()).days < 7


def test_a_date_word_deadline_before_the_start_is_still_rejected():
    with pytest.raises(ValueError) as err:
        build_task({"todo": "Buy milk", "start_time": "in 2 days", "deadline": "tomorrow"})
    assert str(err.value) == "The deadline must be after the start time."


def test_an_update_moves_the_tasks_own_deadline():
    deadline = (datetime.now().astimezone() + timedelta(days=3)).replace(hour=17, minute=0, second=0, microsecond=0)
    stored = build_task({"todo": "Send invoice", "deadline": deadline.isoformat()})
    moved = apply_task_update(stored, {"deadline": "push it back 2 days"})
    assert parse_task_time(moved.deadline) == deadline + timedelta(days=2)
    assert apply_task_update(stored, {"deadline": "no rush"}).deadline == stored.deadline


def test_the_default_start_time_is_local():
    start = datetime.fromisoformat(Task(todo="a").start_time)
    assert start.utcoffset() == datetime.now().astimezone().utcoffset()


def test_each_task_gets_its_own_id_and_start_time():
    first = Task(todo="a")
    second = Task(todo="b")
    assert first.id != second.id
    assert parse_task_time(first.start_time) <= parse_task_time(second.start_time)
    assert parse_task_time(first.start_time).tzinfo is not None


def agent_with_state(state: dict) -> TodoListAgent:
    agent = object.__new__(TodoListAgent)
    agent.id = "todo_agent"
    agent.get_agent_state = Mock(return_value=state)  # type: ignore[method-assign]
    agent.update_state = Mock()  # type: ignore[method-assign]
    return agent


def written_patch(agent: TodoListAgent) -> dict:
    kwargs = agent.update_state.call_args.kwargs  # type: ignore[attr-defined]
    assert kwargs["update_format"] == StateUpdateFormat.JSON_MERGE_PATCH
    return kwargs["update"]


def test_a_change_writes_only_the_tasks_it_touches():
    saved = Task(id="t1", todo="Book flights").model_dump()
    agent = agent_with_state({"tasks": {"t1": saved}})
    added = Task(id="t2", todo="Renew passport")

    agent._write_tasks(Mock(), changed=[added], deleted=["t0"])

    assert written_patch(agent) == {"tasks": {"t2": added.model_dump(), "t0": None}}


def test_tasks_saved_as_a_list_are_saved_by_id():
    first = Task(id="t1", todo="Book flights").model_dump()
    second = Task(id="t2", todo="Buy milk").model_dump()
    agent = agent_with_state({"tasks": [first, second]})
    added = Task(id="t3", todo="Renew passport")

    assert [t.id for t in agent.get_tasks()] == ["t1", "t2"]
    agent._write_tasks(Mock(), changed=[added], deleted=["t2"])

    assert written_patch(agent) == {"tasks": {"t1": first, "t3": added.model_dump()}}


def test_state_changes_are_sent_as_a_refresh():
    agent = agent_with_state({"tasks": {"t1": Task(id="t1", todo="Book flights").model_dump()}})
    ctx = Mock()
    ctx.payload = SimpleNamespace(state_owner=StateOwner.AGENT, agent_id="todo_agent")

    agent.on_state_updated({}, ctx)

    response = ctx.send.call_args.args[0]
    assert isinstance(response, ListTasksResponse)
    assert response.refresh is True
    assert [t.id for t in response.tasks] == ["t1"]
    assert ListTasksResponse(tasks=[]).refresh is False


def test_a_missing_task_is_reported_by_id():
    agent = agent_with_state({"tasks": {}})
    with pytest.raises(ValueError) as err:
        agent._find_task("no-such-task")
    assert str(err.value) == "Task no-such-task was not found."
