"""Run a guild in a test, and talk to it as a user does."""

from contextlib import contextmanager
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Iterator, List, Optional, Sequence, Union

from pydantic import BaseModel
import shortuuid

from rustic_ai.core.agents.system.launch import AgentLaunchEvent
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild.agent import Agent
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionRequest,
    UserMessage,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import GuildSpec, GuildTopics
from rustic_ai.core.guild.guild import Guild
from rustic_ai.core.guild.metastore.database import Metastore
from rustic_ai.core.messaging.core.message import AgentTag, Message, MessageConstants
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.json_utils import JsonDict
from rustic_ai.core.utils.priority import Priority

USER_ID = "test_user"
PROBE_ID = "test_user_chat"

Format = Union[str, type[BaseModel]]


def _name_of(format: Format) -> str:
    return format if isinstance(format, str) else get_qualified_class_name(format)


class RunningGuild:
    """A guild that ``run_guild`` started, with a user in its chat."""

    def __init__(self, guild: Guild, probe: ProbeAgent):
        self.guild = guild
        self._probe = probe
        self._chat_topic = UserProxyAgent.get_user_notifications_topic(USER_ID)

    @property
    def id(self) -> str:
        """The guild's id. Each run has its own, so that runs of the same guild don't share messages."""
        return self.guild.id

    def send(self, message: Union[str, BaseModel, JsonDict], format: Optional[Format] = None) -> None:
        """Send a message to the chat as the user. Text goes as the ``ChatCompletionRequest`` a chat sends."""
        if isinstance(message, str):
            message = ChatCompletionRequest(messages=[UserMessage(content=message)])
        inner = Message(
            id_obj=self._probe._generate_id(Priority.NORMAL),
            topics=GuildTopics.DEFAULT_TOPICS[0],
            sender=AgentTag(id=USER_ID, name=USER_ID),
            **self._content(message, format),
        )
        self._probe.publish(UserProxyAgent.get_user_inbox_topic(USER_ID), inner)

    def publish(self, topic: str, message: Union[BaseModel, JsonDict], format: Optional[Format] = None) -> None:
        """Send a message straight to a topic, with the guild's routes, to test one part of the guild."""
        self._probe.publish_dict_with_guild_route(topic, **self._content(message, format))

    def messages(self, format: Optional[Format] = None, topic: Optional[str] = None) -> List[Message]:
        """What the guild sent to the chat so far, in order, without the user's own messages.

        ``topic`` reads all of another topic instead, one of those given to ``run_guild`` as ``listen_to``.
        """
        read_from = topic or self._chat_topic
        if read_from not in self._probe.subscribed_topics:
            raise ValueError(f"The test doesn't listen to {read_from}: add it to run_guild's listen_to")
        return [
            message
            for message in sorted(self._probe.received_messages)
            if message.topic_published_to == read_from
            and (format is None or message.format == _name_of(format))
            and not self._is_the_users(message)
        ]

    def errors(self) -> List[Message]:
        """The errors the guild reported on its error topic."""
        return self.messages(topic=GuildTopics.ERROR_TOPIC)

    def wait_for(
        self, format: Optional[Format] = None, count: int = 1, topic: Optional[str] = None, timeout: float = 10.0
    ) -> List[Message]:
        """Wait until there are ``count`` such messages, and return all there are. See ``messages``."""
        self.wait_until(lambda: len(self.messages(format, topic)) >= count, timeout, f"{count} message(s)")
        return self.messages(format, topic)

    def wait_until(self, condition: Callable[[], Any], timeout: float = 10.0, what: str = "the condition") -> None:
        """Wait until ``condition`` holds. If it doesn't in time, fail with what the guild has sent."""
        if not _wait(condition, timeout):
            chat = [f"  {m.format}: {m.payload}" for m in self.messages()] or ["  nothing"]
            errors = [f"  {m.payload}" for m in self.errors()] or ["  none"]
            raise AssertionError(
                "\n".join([f"Waited {timeout} s for {what}. The chat got:", *chat, "Errors:", *errors])
            )

    def agent(self, agent_id: str) -> Agent:
        """A running agent, by its id, to look at its state."""
        agent = _find_agent(self.guild, agent_id)
        if agent is None:
            raise KeyError(f"No agent {agent_id} runs in the guild")
        return agent

    def _is_the_users(self, message: Message) -> bool:
        header = message.forward_header
        return header is not None and header.on_behalf_of.id == self._probe.id

    @staticmethod
    def _content(message: Union[BaseModel, JsonDict], format: Optional[Format]) -> dict[str, Any]:
        if isinstance(message, BaseModel):
            return {"payload": message.model_dump(mode="json"), "format": _name_of(format or type(message))}
        return {"payload": message, "format": _name_of(format or MessageConstants.RAW_JSON_FORMAT)}


def _wait(condition: Callable[[], Any], timeout: float) -> bool:
    limit = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= limit:
            return False
        time.sleep(0.02)
    return True


def _find_agent(guild: Guild, agent_id: str) -> Optional[Agent]:
    wrapper = guild.execution_engine.agent_tracker.get_agent_wrapper(guild.id, agent_id)
    return getattr(wrapper, "agent", None)


def _launch_failures(guild: Guild) -> List[str]:
    probe = _find_agent(guild, PROBE_ID)
    events = [
        AgentLaunchEvent.model_validate(message.payload)
        for message in (list(probe.received_messages) if isinstance(probe, ProbeAgent) else [])
        if message.format == get_qualified_class_name(AgentLaunchEvent)
    ]
    return [event.message for event in events if event.terminal]


@contextmanager
def _metastore() -> Iterator[str]:
    """The metastore the test already has, or a temporary one."""
    if Metastore.has_engine():
        Metastore.create_db()
        yield Metastore.get_db_url()
        return
    with tempfile.TemporaryDirectory() as folder:
        url = f"sqlite:///{Path(folder) / 'metastore.db'}"
        Metastore.initialize_engine(url)
        try:
            yield url
        finally:
            Metastore.drop_db()


@contextmanager
def run_guild(
    guild: Union[GuildSpec, GuildBuilder],
    listen_to: Sequence[str] = (),
    organization_id: str = "test_organization_id",
    launch_timeout: float = 20.0,
) -> Iterator[RunningGuild]:
    """Start a guild with its manager, as it runs in production, put a user in its chat, and stop it afterwards.

    Example:
        ```python
        with run_guild(GuildBuilder.from_yaml_file("guild.yaml")) as guild:
            guild.send("Hello")
            [answer] = guild.wait_for(ChatCompletionResponse)
        ```

    With the default execution engine, agents run in the thread that sends: ``send`` returns when they are done, and no
    timeout stops an agent that hangs. The metastore is the process's own, so run one test at a time in a process.

    Args:
        guild: The guild. Its agents must run in this process, as they do with the default execution engine.
        listen_to: More topics to read, beside the chat and the error topic.
        organization_id: The organization the guild runs for.
        launch_timeout: How many seconds its agents have to start.
    """
    spec = (guild.build_spec() if isinstance(guild, GuildBuilder) else guild).model_copy(deep=True)
    spec.id = f"{spec.id}-{shortuuid.uuid()}"
    chat = AgentBuilder(ProbeAgent).set_id(PROBE_ID).set_name(PROBE_ID).set_description("Reads the chat for a test")
    own_topics = (GuildTopics.ERROR_TOPIC, GuildTopics.AGENT_LIFECYCLE_TOPIC)
    for topic in {UserProxyAgent.get_user_notifications_topic(USER_ID), *own_topics, *listen_to}:
        chat.add_additional_topic(topic)
    user = (
        AgentBuilder(UserProxyAgent)
        .set_id(UserProxyAgent.get_user_agent_id(USER_ID))
        .set_name(USER_ID)
        .set_description("The user of a test")
        .set_properties({"user_id": USER_ID})
        .add_additional_topic(UserProxyAgent.get_user_inbox_topic(USER_ID))
        .add_additional_topic(UserProxyAgent.get_user_outbox_topic(USER_ID))
        .add_additional_topic(UserProxyAgent.BROADCAST_TOPIC)
    )
    # First, so that they are there when the guild's own agents start.
    spec.agents = [*(agent.listen_to_default_topic(False).build_spec() for agent in (chat, user)), *spec.agents]
    expected = [agent.id for agent in spec.agents]

    with _metastore() as url:
        running = GuildBuilder.from_spec(spec).bootstrap(url, organization_id)
        try:

            def started() -> bool:
                return all(_find_agent(running, id) for id in expected)

            _wait(lambda: started() or _launch_failures(running), launch_timeout)
            if failures := _launch_failures(running):
                raise RuntimeError("\n".join(failures))
            if not started():
                missing = [id for id in expected if not _find_agent(running, id)]
                raise RuntimeError(f"These agents didn't start in this process in {launch_timeout} s: {missing}")
            probe = _find_agent(running, PROBE_ID)
            assert isinstance(probe, ProbeAgent)
            yield RunningGuild(running, probe)
        finally:
            running.shutdown()
