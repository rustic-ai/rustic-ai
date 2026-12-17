"""The test harness records an agent's activity apart from the messages it returns."""

import time

from pydantic import BaseModel

from rustic_ai.core.guild.agent import Agent, ProcessContext, processor
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentActivity,
    AgentActivityKind,
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.guild.dsl import BaseAgentProps
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils import GemstoneGenerator
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority

from rustic_ai.testing.helpers import get_recorded_activity, wrap_agent_for_testing


class Job(BaseModel):
    wait: bool = False


class Result(BaseModel):
    done: bool = True


class Searcher(Agent[BaseAgentProps]):
    @processor(Job)
    def search(self, ctx: ProcessContext[Job]) -> None:
        if ctx.payload.wait:
            ctx.waiting_for_user("Solve the CAPTCHA in the Chrome window to continue.")
            time.sleep(0.01)
            ctx.done_waiting()
        ctx.send(Result())


def _message(payload: BaseModel) -> Message:
    return Message(
        id_obj=GemstoneGenerator(2).get_id(Priority.NORMAL),
        topics="default_topic",
        sender=AgentTag(id="user", name="User"),
        format=get_qualified_class_name(type(payload)),
        payload=payload.model_dump(),
    )


def test_activity_is_recorded_apart_from_results():
    spec = AgentBuilder(Searcher).set_id("searcher").set_name("Searcher").set_description("s").build_spec()
    agent, results = wrap_agent_for_testing(spec)

    message = _message(Job(wait=True))
    agent._on_message(message)

    # The results are the agent's own messages, as before.
    assert [m.format for m in results] == [get_qualified_class_name(Result)]

    activity = [AgentActivity.model_validate(m.payload) for m in get_recorded_activity(agent)]
    assert [a.kind for a in activity] == [
        AgentActivityKind.WORKING,
        AgentActivityKind.WAITING_FOR_USER,
        AgentActivityKind.WORKING,
        AgentActivityKind.IDLE,
    ]
    assert activity[1].reason == "Solve the CAPTCHA in the Chrome window to continue."
    assert all(a.message_id == message.id for a in activity)
    for recorded in get_recorded_activity(agent):
        assert recorded.routing_slip is None and recorded.message_history == []
        assert recorded.session_state is None and recorded.in_response_to is None


def test_an_agent_that_never_waits_records_working_and_idle():
    spec = AgentBuilder(Searcher).set_id("searcher").set_name("Searcher").set_description("s").build_spec()
    agent, results = wrap_agent_for_testing(spec)
    agent._on_message(_message(Job()))
    assert len(results) == 1
    kinds = [AgentActivity.model_validate(m.payload).kind for m in get_recorded_activity(agent)]
    assert kinds == [AgentActivityKind.WORKING, AgentActivityKind.IDLE]
