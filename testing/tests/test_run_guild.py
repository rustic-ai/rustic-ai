import pytest

from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.agents.testutils import EchoAgent
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.llm.models import ChatCompletionRequest
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.metastore.database import Metastore
from rustic_ai.core.messaging.core.message import RoutingRule
from rustic_ai.core.state.models import StateUpdateFormat
from rustic_ai.core.ui_protocol.types import MarkdownFormat, TextFormat

from rustic_ai.testing.guild import run_guild


class Greeter(Agent):
    @agent.processor(TextFormat)
    def greet(self, ctx: agent.ProcessContext[TextFormat]) -> None:
        self.update_state(ctx, StateUpdateFormat.JSON_MERGE_PATCH, {"last": ctx.payload.text})
        ctx.send(MarkdownFormat(text=f"Hello, **{ctx.payload.text}**"))

    @agent.processor(ErrorMessage)
    def fail(self, ctx: agent.ProcessContext[ErrorMessage]) -> None:
        raise ValueError("broken")


def a_guild(agent_class: type[Agent] = Greeter) -> GuildBuilder:
    greeter = AgentBuilder(agent_class).set_id("greeter").set_name("greeter").set_description("Greets").build_spec()
    to_chat = {"agent": {"name": "greeter"}, "destination": {"topics": "user_message_broadcast"}, "route_times": -1}
    return (
        GuildBuilder("greetings", "Greetings", "Says hello")
        .add_agent_spec(greeter)
        .add_route(RoutingRule.model_validate(to_chat))
    )


@pytest.mark.parametrize("as_spec", [False, True])
def test_a_user_gets_an_answer(as_spec):
    with run_guild(a_guild().build_spec() if as_spec else a_guild()) as guild:
        guild.send(TextFormat(text="Ada"))
        [answer] = guild.wait_for(MarkdownFormat)
        assert answer.payload["text"] == "Hello, **Ada**"
        guild.send({"text": "Grace"}, TextFormat)
        assert len(guild.wait_for(MarkdownFormat, count=2)) == 2
        assert [m.format for m in guild.messages()] == [answer.format] * 2, "the user's own messages aren't among them"
        greeter = guild.agent("greeter")
        guild.wait_until(lambda: greeter.get_agent_state().get("last") == "Grace")
        assert guild.errors() == []


def test_text_goes_as_a_chat_message():
    with run_guild(a_guild(EchoAgent)) as guild:
        guild.send("Hello")
        [answer] = guild.wait_for()
        assert ChatCompletionRequest.model_validate(answer.payload).messages[0].content == "Hello"


def test_a_message_can_go_to_a_topic_and_another_topic_be_read():
    builder = a_guild()
    builder.guild_spec_dict["agents"][0].additional_topics = ["work"]
    with run_guild(builder, listen_to=["work"]) as guild:
        guild.publish("work", TextFormat(text="Ada"))
        assert guild.wait_for(MarkdownFormat)
        with pytest.raises(ValueError, match="listen_to"):
            guild.messages(topic="elsewhere")
        with pytest.raises(KeyError, match="nobody"):
            guild.agent("nobody")


def test_waiting_in_vain_says_what_there_was():
    with run_guild(a_guild()) as guild:
        guild.send(TextFormat(text="Ada"))
        guild.wait_for(MarkdownFormat)
        with pytest.raises(AssertionError, match=r"(?s)Waited 0.1 s.*Hello, \*\*Ada\*\*.*Errors:\n  none"):
            guild.wait_for("something.Else", timeout=0.1)


def test_runs_of_one_guild_share_nothing():
    for name in ("Ada", "Grace"):
        with run_guild(a_guild()) as guild:
            assert guild.messages() == [] and not guild.agent("greeter").get_agent_state()
            guild.send(TextFormat(text=name))
            assert [m.payload["text"] for m in guild.wait_for(MarkdownFormat)] == [f"Hello, **{name}**"]
        assert not Metastore.is_initialized(), "the temporary metastore is gone"


def test_it_uses_the_metastore_a_test_already_has(database):
    with run_guild(a_guild()) as guild:
        guild.send(TextFormat(text="Ada"))
        assert guild.wait_for(MarkdownFormat)
    assert Metastore.is_initialized() and Metastore.get_db_url() == database


class NeverStarts(Agent):
    def __init__(self) -> None:
        raise RuntimeError("No key")


def test_an_agent_that_does_not_start_is_named():
    with pytest.raises(RuntimeError, match="greeter could not start: RuntimeError: No key"):
        with run_guild(a_guild(NeverStarts)):
            pass
    assert not Metastore.is_initialized()


def test_it_leaves_a_database_it_did_not_open(tmp_path):
    file = tmp_path / "mine.db"
    Metastore.get_engine(f"sqlite:///{file}")
    try:
        with run_guild(a_guild()) as guild:
            guild.send(TextFormat(text="Ada"))
            assert guild.wait_for(MarkdownFormat)
        assert file.exists() and Metastore.get_db_url() == f"sqlite:///{file}"
    finally:
        Metastore.drop_db()
