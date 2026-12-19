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
    find_task,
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
    tomorrow = (datetime.now() + timedelta(days=1)).date()
    start = parse_task_time(task.start_time)
    assert start.date() == tomorrow
    assert (start.hour, start.minute) == (8, 0)
    deadline = parse_task_time(task.deadline)
    assert deadline.tzinfo is not None
    # The first Friday on or after the start: run on a Friday, that is the next one.
    assert deadline.date() == tomorrow + timedelta(days=(4 - tomorrow.weekday()) % 7)
    assert (deadline.hour, deadline.minute, deadline.second) == (23, 59, 59)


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


def _appointment(days: int = 5, hour: int = 10) -> Task:
    start = (datetime.now().astimezone() + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return build_task({"todo": "Dentist appointment", "start_time": start.isoformat()})


@pytest.mark.parametrize("field", ["deadline", "start_time"])
def test_a_shift_moves_an_appointment_without_giving_it_a_deadline(field):
    # Models send "+2 days" as a deadline even for an appointment, which has only a start.
    stored = _appointment()
    moved = apply_task_update(stored, {field: "+2 days"})
    assert parse_task_time(moved.start_time) == parse_task_time(stored.start_time) + timedelta(days=2)
    assert moved.deadline is None


def test_a_new_date_without_a_time_keeps_the_appointments_time():
    stored = _appointment()
    moved = parse_task_time(apply_task_update(stored, {"start_time": "next tuesday"}).start_time).astimezone()
    assert moved.weekday() == 1 and (moved.hour, moved.minute) == (10, 0)
    assert apply_task_update(stored, {"start_time": "next tuesday 3pm"}).start_time.startswith(
        moved.date().isoformat() + "T15:00"
    )


def test_a_new_date_without_a_time_keeps_the_deadlines_time():
    deadline = (datetime.now().astimezone() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    stored = build_task({"todo": "Team meeting prep", "deadline": deadline.isoformat()})
    moved = parse_task_time(apply_task_update(stored, {"deadline": "next friday"}).deadline).astimezone()
    assert moved.weekday() == 4 and (moved.hour, moved.minute) == (9, 0)


def test_a_new_date_for_an_appointment_moves_it():
    # "move the dentist appointment to next tuesday" arrives as a deadline.
    moved = apply_task_update(_appointment(), {"deadline": "next tuesday"})
    start = parse_task_time(moved.start_time).astimezone()
    assert moved.deadline is None and start.weekday() == 1 and start.hour == 10


def test_a_first_deadline_is_due_at_the_end_of_the_day():
    # A task added a while ago has a past start; its time of day is not the user's.
    stored = build_task(
        {"todo": "Call mom", "start_time": (datetime.now().astimezone() - timedelta(hours=3)).isoformat()}
    )
    due = parse_task_time(apply_task_update(stored, {"deadline": "friday"}).deadline).astimezone()
    assert due.weekday() == 4 and (due.hour, due.minute, due.second) == (23, 59, 59)
    started = parse_task_time(apply_task_update(stored, {"start_time": "next monday"}).start_time).astimezone()
    assert (started.hour, started.minute) == (0, 0)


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
    assert str(err.value) == "No task matches 'no-such-task'. Ask the user which task they mean, by its name."


def _board():
    names = ["Buy groceries", "Team meeting prep", "Client meeting notes", "Call mom", "Call mom and dad"]
    return [build_task({"id": f"task_{i}", "todo": name}) for i, name in enumerate(names)]


@pytest.mark.parametrize(
    "words, task_id",
    [
        ("task_0", "task_0"),
        ("buy groceries", "task_0"),
        ("the groceries task", "task_0"),
        ("Grocery", "task_0"),
        ("client meeting", "task_2"),
        ("call mom", "task_3"),
        ("Call mom and dad", "task_4"),
    ],
)
def test_a_task_is_found_by_its_id_or_the_users_words(words, task_id):
    assert find_task(_board(), words).id == task_id


def test_words_that_fit_several_tasks_name_them_so_the_user_can_choose():
    with pytest.raises(ValueError) as err:
        find_task(_board(), "the meeting")
    assert '"Team meeting prep" (task_1' in str(err.value) and '"Client meeting notes" (task_2' in str(err.value)


@pytest.mark.parametrize("words", ["the gym task", "task", "task_99"])
def test_words_that_fit_no_task_are_an_error(words):
    with pytest.raises(ValueError, match="No task matches"):
        find_task(_board(), words)


@pytest.mark.parametrize(
    "fields",
    [
        {"start_time": "by tomorrow 9am"},
        {"start_time": "by tomorrow 9am", "deadline": "by tomorrow 9am"},
        {"start_time": "due tomorrow 9am", "deadline": "tomorrow 9am"},
    ],
)
def test_a_start_time_phrased_as_a_due_date_is_the_deadline(fields):
    task = build_task({"todo": "Send invoice", **fields})
    due = parse_task_time(task.deadline).astimezone()
    assert due.date() == (datetime.now().astimezone() + timedelta(days=1)).date() and due.hour == 9
    assert abs(parse_task_time(task.start_time) - datetime.now().astimezone()) < timedelta(minutes=1)


def test_a_start_time_with_its_own_deadline_is_kept():
    task = build_task({"todo": "Report", "start_time": "monday", "deadline": "by friday"})
    assert parse_task_time(task.start_time).astimezone().weekday() == 0
