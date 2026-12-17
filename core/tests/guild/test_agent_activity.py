"""An agent's activity: Working while it handles a message, Idle when done, and Waiting for you.

The agent sends each change on its own thread, straight to the guild manager's inbox
(launch-verdicts-and-agent-status.md, "How activity is sent").
"""

import threading
import time
from typing import List
from unittest.mock import MagicMock

from pydantic import BaseModel
import pytest

from rustic_ai.core.guild.agent import Agent, ProcessContext, processor
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentActivity,
    AgentActivityKind,
    HealthConstants,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import BaseAgentProps, GuildTopics
from rustic_ai.core.guild.execution.utils import build_agent_from_spec
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils import GemstoneGenerator
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.gemstone_id import ClockMovedBackwardsError
from rustic_ai.core.utils.priority import Priority


class Task(BaseModel):
    sleep_s: float = 0.0
    wait_reasons: List[str] = []
    done_waiting: bool = False
    fail: bool = False


class Done(BaseModel):
    ok: bool = True


class Worker(Agent[BaseAgentProps]):
    @processor(Task)
    def work(self, ctx: ProcessContext[Task]) -> None:
        for reason in ctx.payload.wait_reasons:
            ctx.waiting_for_user(reason)
        if ctx.payload.done_waiting:
            ctx.done_waiting()
        if ctx.payload.sleep_s:
            time.sleep(ctx.payload.sleep_s)
        if ctx.payload.fail:
            raise RuntimeError("failed")
        ctx.send(Done())


class TwoProcessors(Agent[BaseAgentProps]):
    @processor(Task)
    def first(self, ctx: ProcessContext[Task]) -> None:
        ctx.send(Done())

    @processor(Task)
    def second(self, ctx: ProcessContext[Task]) -> None:
        ctx.send(Done())


class EssentialOnly(Agent[BaseAgentProps]):
    @processor(Task, handle_essential=True)
    def platform(self, ctx: ProcessContext[Task]) -> None:
        ctx.waiting_for_user("never reported")
        ctx.send(Done())


class Silent(Agent[BaseAgentProps]):
    reports_activity = False

    @processor(Task)
    def work(self, ctx: ProcessContext[Task]) -> None:
        ctx.waiting_for_user("never reported")
        ctx.send(Done())


GUILD_ID = "activity-guild"


def _build(cls) -> Agent:
    spec = AgentBuilder(cls).set_id("worker").set_name("Worker").set_description("worker").build_spec()
    guild_spec = GuildBuilder(GUILD_ID, "Activity", "Activity").build_spec()
    agent = build_agent_from_spec(spec, guild_spec, {}, MagicMock, {}, 1, organization_id="org")
    agent._launch_id = "launch-1"
    return agent


def _published(agent: Agent) -> List[Message]:
    return [call.args[0] for call in agent._client.publish.call_args_list]


def _activity(agent: Agent) -> List[Message]:
    name = get_qualified_class_name(AgentActivity)
    return [m for m in _published(agent) if m.format == name]


def _kinds(agent: Agent) -> List[str]:
    return [AgentActivity.model_validate(m.payload).kind.value for m in _activity(agent)]


def _deliver(agent: Agent, payload: BaseModel, topic: str = "default_topic", **kw) -> Message:
    message = Message(
        id_obj=GemstoneGenerator(9).get_id(Priority.NORMAL),
        topics=topic,
        sender=AgentTag(id="someone", name="Someone"),
        format=get_qualified_class_name(type(payload)),
        payload=payload.model_dump(),
        **kw,
    )
    message.topic_published_to = topic
    agent._on_message(message)
    return message


def test_working_then_idle_with_the_message_id_on_the_processors_thread():
    agent = _build(Worker)
    threads: List[int] = []
    agent._client.publish.side_effect = lambda m: threads.append(threading.get_ident())

    message = _deliver(agent, Task(sleep_s=0.05))

    assert _kinds(agent) == ["working", "idle"]
    events = [AgentActivity.model_validate(m.payload) for m in _activity(agent)]
    assert all(e.message_id == message.id for e in events)
    assert all(e.launch_id == "launch-1" for e in events)
    assert set(threads) == {threading.get_ident()}
    # Working went out before the processor's own message, Idle after it.
    formats = [m.format for m in _published(agent)]
    assert formats.index(get_qualified_class_name(Done)) == 1


def test_activity_ids_only_grow():
    agent = _build(Worker)
    _deliver(agent, Task())
    _deliver(agent, Task(wait_reasons=["a"]))
    ids = [m.id for m in _activity(agent)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)


def test_the_envelope_is_minimal():
    agent = _build(Worker)
    _deliver(agent, Task(), session_state={"secret": 1}, thread=[1, 2])
    working = _activity(agent)[0]
    assert working.topics == GuildTopics.get_agent_inbox(GuildHelper.get_manager_agent_id(GUILD_ID))
    assert working.priority == Priority.HIGH
    assert working.routing_slip is None
    assert working.message_history == []
    assert working.session_state is None
    assert working.in_response_to is None
    assert working.thread == [working.id]  # a new message, not a reply
    assert working.ttl == HealthConstants.ACTIVITY_TTL_SECONDS
    assert working.sender == agent.get_agent_tag()


def test_a_handle_essential_processor_records_nothing():
    agent = _build(EssentialOnly)
    _deliver(agent, Task(), topic=GuildTopics.GUILD_STATUS_TOPIC)
    assert _activity(agent) == []
    assert any(m.format == get_qualified_class_name(Done) for m in _published(agent))


def test_an_agent_that_opts_out_records_nothing():
    agent = _build(Silent)
    _deliver(agent, Task())
    assert _activity(agent) == []


def test_two_processors_are_one_stretch_of_working():
    agent = _build(TwoProcessors)
    _deliver(agent, Task())
    assert _kinds(agent) == ["working", "idle"]


def test_waiting_is_sent_at_once_and_a_second_call_replaces_the_reason():
    agent = _build(Worker)
    _deliver(agent, Task(wait_reasons=["Solve the CAPTCHA", "Accept the cookies"]))
    events = [AgentActivity.model_validate(m.payload) for m in _activity(agent)]
    assert [e.kind for e in events] == [
        AgentActivityKind.WORKING,
        AgentActivityKind.WAITING_FOR_USER,
        AgentActivityKind.WAITING_FOR_USER,
        AgentActivityKind.IDLE,
    ]
    assert [e.reason for e in events] == [None, "Solve the CAPTCHA", "Accept the cookies", None]


def test_done_waiting_returns_to_working():
    agent = _build(Worker)
    _deliver(agent, Task(wait_reasons=["Solve it"], done_waiting=True))
    assert _kinds(agent) == ["working", "waiting_for_user", "working", "idle"]


def test_done_waiting_without_a_wait_does_nothing():
    agent = _build(Worker)
    _deliver(agent, Task(done_waiting=True))
    assert _kinds(agent) == ["working", "idle"]


def test_a_raised_exception_ends_the_wait():
    agent = _build(Worker)
    _deliver(agent, Task(wait_reasons=["Solve it"], fail=True))
    assert _kinds(agent) == ["working", "waiting_for_user", "idle"]


def test_a_raising_id_generator_never_fails_the_processor():
    agent = _build(Worker)
    real = agent._id_generator.get_id
    calls = {"n": 0}

    def flaky(priority):
        calls["n"] += 1
        if priority == Priority.HIGH:
            raise ClockMovedBackwardsError("Clock moved backwards!")
        return real(priority)

    agent._id_generator.get_id = flaky  # type: ignore[method-assign]
    _deliver(agent, Task(wait_reasons=["x"], done_waiting=True))
    assert _activity(agent) == []
    assert [m.format for m in _published(agent)] == [get_qualified_class_name(Done)]


def test_a_failing_publish_never_fails_the_processor():
    agent = _build(Worker)

    def publish(message):
        if message.format == get_qualified_class_name(AgentActivity):
            raise ConnectionError("bus down")

    agent._client.publish.side_effect = publish
    _deliver(agent, Task())
    assert any(c.args[0].format == get_qualified_class_name(Done) for c in agent._client.publish.call_args_list)


def test_waiting_for_user_outside_a_tracked_message_does_nothing():
    agent = _build(Worker)
    message = Message(
        id_obj=GemstoneGenerator(9).get_id(Priority.NORMAL),
        topics="default_topic",
        sender=AgentTag(id="someone"),
        payload={"a": 1},
    )
    ctx = ProcessContext(agent, message, "work")
    ctx.waiting_for_user("nobody hears")
    ctx.done_waiting()
    assert _activity(agent) == []


@pytest.mark.parametrize("threads", [8])
def test_the_id_generator_never_repeats_an_id_across_threads(threads):
    generator = GemstoneGenerator(1)
    ids: List[int] = []
    lock = threading.Lock()

    def draw():
        local = [generator.get_id(Priority.HIGH).to_int() for _ in range(2000)]
        with lock:
            ids.extend(local)

    workers = [threading.Thread(target=draw) for _ in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert len(ids) == len(set(ids)) == threads * 2000


# -- work for another guild's request (service-activity.md) ---------------------------------------


def _stack(*guilds):
    from rustic_ai.core.messaging.core.message import GuildStackEntry

    return [GuildStackEntry(guild_id=g, saga_id=f"saga-{g}") for g in guilds]


def test_a_report_for_another_guilds_request_names_it_and_goes_on_the_activity_topic():
    agent = _build(Worker)
    _deliver(agent, Task(), origin_guild_stack=_stack("council"))

    reports = _activity(agent)
    assert [AgentActivity.model_validate(m.payload).kind.value for m in reports] == ["working", "idle"]
    for report in reports:
        assert AgentActivity.model_validate(report.payload).origin_guild_id == "council"
        manager_inbox = GuildTopics.get_agent_inbox(GuildHelper.get_manager_agent_id(GUILD_ID))
        assert report.topics == [manager_inbox, GuildTopics.GUILD_ACTIVITY_TOPIC]
        assert [e.guild_id for e in report.origin_guild_stack] == ["council"]
        assert report.origin_guild_stack[0].saga_id == "saga-council"
        assert report.routing_slip is not None, "the guild's routes take the report on"


def test_a_report_for_the_guilds_own_work_is_unchanged():
    agent = _build(Worker)
    _deliver(agent, Task())

    manager_inbox = GuildTopics.get_agent_inbox(GuildHelper.get_manager_agent_id(GUILD_ID))
    for report in _activity(agent):
        assert AgentActivity.model_validate(report.payload).origin_guild_id is None
        assert report.topics == manager_inbox
        assert report.origin_guild_stack == []
        assert report.routing_slip is None


def test_a_stack_whose_top_is_this_guild_is_its_own_work():
    agent = _build(Worker)
    _deliver(agent, Task(), origin_guild_stack=_stack(GUILD_ID))

    for report in _activity(agent):
        assert AgentActivity.model_validate(report.payload).origin_guild_id is None
        assert report.origin_guild_stack == []


class PassesOn(Agent[BaseAgentProps]):
    @processor(AgentActivity)
    def pass_on(self, ctx: ProcessContext[AgentActivity]) -> None:
        ctx.send(Done())


def test_handling_an_activity_report_is_never_reported():
    agent = _build(PassesOn)
    _deliver(
        agent,
        AgentActivity(kind=AgentActivityKind.WORKING, origin_guild_id="council"),
        topic=GuildTopics.GUILD_ACTIVITY_TOPIC,
        origin_guild_stack=_stack("council"),
    )

    assert _activity(agent) == []
    assert any(m.format == get_qualified_class_name(Done) for m in _published(agent))
