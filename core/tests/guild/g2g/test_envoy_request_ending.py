"""
Tests for tracked guild-to-guild requests.

- An envoy tracks only its request_formats: it marks the stack entry it pushes as waiting for an answer
  and writes a pending entry in guild state. Other formats are forwarded as they always were.
- The asking guild's gateway decides each tracked request once: by its answer, by the runtime's
  RemoteRequestFailed for a target that is down, or by the reply deadline passing (started again by a
  progress reply). Whatever arrives later for the request is dropped.
- A failure is sent into the asking guild as if it had come back from the target, and a gateway never
  forwards a RemoteRequestFailed to another guild.

Tests wait for a condition (a message, a guild state entry, a log line), never a fixed sleep.
"""

import logging
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Callable, List, Optional

import pytest

from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.mixins.health import AgentActivity
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.g2g import (
    REMOTE_REQUEST_FAILED_FORMAT,
    BoundaryAgent,
    BoundaryContext,
    EnvoyAgent,
    EnvoyAgentProps,
    GatewayAgent,
    GatewayAgentProps,
    RemoteRequestFailed,
)
from rustic_ai.core.guild.g2g import envoy_agent as envoy_module
from rustic_ai.core.guild.g2g import (
    get_decided_state_key,
    get_pending_state_key,
    get_saga_state_key,
)
from rustic_ai.core.messaging import AgentTag, GuildStackEntry, Message, Priority
from rustic_ai.core.messaging.core.boundary_client import BoundaryClient
from rustic_ai.core.messaging.core.message import (
    ProcessStatus,
    RoutingDestination,
    RoutingRule,
    RoutingSlip,
)
from rustic_ai.core.utils import JsonDict
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name

BACKEND: tuple[str, str, JsonDict] = ("rustic_ai.core.messaging.backend", "InMemoryMessagingBackend", {})
FORGE = AgentTag(id="forge_runtime", name="Forge")
ACTIVITY = get_qualified_class_name(AgentActivity)
GOLDEN = Path(__file__).parent / "golden" / "remote_request_failed_forge.json"

PENDING_FIELDS = {
    "envoy_id",
    "target_guild",
    "request_id",
    "request_format",
    "thread",
    "priority",
    "origin_guild_stack",
    "forwarded_at",
    "reply_deadline_seconds",
}


def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def count_logged(caplog, text: str) -> int:
    return sum(1 for record in list(caplog.records) if text in record.getMessage())


class Collector(Agent):
    """Collects what reaches an asking guild's default topic, by format."""

    def __init__(self):
        self.by_format: dict[str, List[Message]] = {}

    @agent.processor(JsonDict)
    def collect(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        self.by_format.setdefault(ctx.message.format, []).append(ctx.message.model_copy(deep=True))

    def got(self, format: str) -> List[Message]:
        return list(self.by_format.get(format, []))


class Remote(BoundaryAgent):
    """Stands in for a target guild and for the runtime: takes the requests forwarded into the guild's inbox,
    and lets the test answer one as the service would, or as the runtime does for a down service."""

    def __init__(self):
        self.requests: List[Message] = []

    @property
    def subscribe_to_shared_inbox(self) -> bool:
        return True

    @agent.processor(
        JsonDict,
        predicate=lambda self, msg: bool(msg.topic_published_to and msg.topic_published_to.startswith("guild_inbox:")),
    )
    def take(self, ctx: BoundaryContext) -> None:
        self.requests.append(ctx.message.model_copy(deep=True))

    def request(self, format: str) -> Message:
        return next(r for r in self.requests if r.format == format)

    def publish(self, message: Message) -> None:
        BoundaryClient(self._client, self.get_organization()).publish_to_guild_inbox(
            message.origin_guild_stack[-1].guild_id, message
        )

    def build(self, request: Message, format: str, payload: JsonDict, sender: Optional[AgentTag] = None) -> Message:
        """A message back for the request, with its origin guild stack unchanged, as a gateway or the runtime
        sends one."""
        return Message(
            id_obj=self._generate_id(Priority.NORMAL),
            topics="answers",
            sender=sender or self.get_agent_tag(),
            payload=payload,
            format=format,
            in_response_to=request.id,
            thread=request.thread + [request.id],
            origin_guild_stack=list(request.origin_guild_stack),
        )

    def answer(
        self,
        request: Message,
        payload: Optional[JsonDict] = None,
        format: str = "MyStateResponse",
        status: Optional[ProcessStatus] = None,
    ) -> Message:
        message = self.build(request, format, payload or {"result": "answered"})
        message.process_status = status
        self.publish(message)
        return message

    def activity(self, request: Message, agent_id: str, kind: str) -> Message:
        """One of the service's agents reporting what it is doing for the request."""
        payload = {"kind": kind, "origin_guild_id": "asking", "agent": {"id": agent_id, "name": agent_id.title()}}
        return self.answer(request, payload, format=ACTIVITY)

    def target_down(self, request: Message, stack: Optional[List[GuildStackEntry]] = None) -> Message:
        message = self.build(
            request,
            REMOTE_REQUEST_FAILED_FORMAT,
            {
                "reason": "target_down",
                "target_guild": self.guild_id,
                "request_format": request.format,
                "detail": "the service isn't running",
            },
            sender=FORGE,
        )
        if stack is not None:
            message.origin_guild_stack = stack
        self.publish(message)
        return message


class SlowLoadGateway(GatewayAgent):
    """A gateway that asks for guild state only when the test lets it, to show what it does before."""

    @agent.processor(
        agent.SelfReadyNotification,
        predicate=lambda self, msg: msg.sender.id == self.id and msg.topic_published_to == self._self_inbox,
        handle_essential=True,
    )
    def load_guild_state(self, ctx: agent.ProcessContext[agent.SelfReadyNotification]) -> None:
        self._ensure_tracking()


def gateway_spec(cls=GatewayAgent, id: str = "gateway", **props):
    return (
        AgentBuilder(cls)
        .set_id(id)
        .set_name(f"Gateway {id}")
        .set_description("gateway")
        .set_properties(GatewayAgentProps(**props))
        .build_spec()
    )


class Setup:
    """An asking guild (gateway, envoy, collector, probe) and a target guild with a Remote."""

    def __init__(
        self,
        database,
        org_id,
        deadline: Optional[float] = None,
        request_formats: Optional[List[str]] = None,
        asking_id: Optional[str] = None,
        target_id: Optional[str] = None,
    ):
        self.database = database
        self.target = (
            GuildBuilder(guild_id=target_id, guild_name="service", guild_description="answers")
            .set_messaging(*BACKEND)
            .bootstrap(database, org_id)
        )
        self.remote: Remote = self.target._add_local_agent(  # type: ignore
            AgentBuilder(Remote).set_id("remote").set_name("Remote").set_description("r").build_spec()
        )
        self.asking = (
            GuildBuilder(guild_id=asking_id, guild_name="asking", guild_description="asks")
            .set_messaging(*BACKEND)
            .bootstrap(database, org_id)
        )
        self.gateway: GatewayAgent = self.asking._add_local_agent(  # type: ignore
            gateway_spec(
                returned_formats=["MyStateResponse", "MyProgress", ACTIVITY], progress_formats=["MyProgress", ACTIVITY]
            )
        )
        self.envoy: EnvoyAgent = self.asking._add_local_agent(  # type: ignore
            AgentBuilder(EnvoyAgent)
            .set_id("envoy")
            .set_name("Envoy")
            .set_description("asks the service")
            .set_properties(
                EnvoyAgentProps(
                    target_guild=self.target.id,
                    formats_to_forward=["MyStateRequest", "MyNotice"] + (request_formats or []),
                    request_formats=["MyStateRequest"] if request_formats is None else request_formats,
                    reply_deadline_seconds=deadline,
                )
            )
            .add_additional_topic("outbound")
            .build_spec()
        )
        self.collector: Collector = self.asking._add_local_agent(  # type: ignore
            AgentBuilder(Collector).set_id("collector").set_name("Collector").set_description("c").build_spec()
        )
        self.probe: ProbeAgent = self.asking._add_local_agent(  # type: ignore
            AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("p").build_spec()
        )
        assert wait_until(lambda: self.gateway._state_loaded), "the gateway loads guild state when it starts"

    def ask(self, turn: str, format: str = "MyStateRequest", session_state: Optional[JsonDict] = None) -> int:
        return self.probe.publish_dict(
            topic="outbound",
            payload={"request_id": turn},
            format=format,
            thread=[42],
            session_state={"turn": turn} if session_state is None else session_state,
        ).to_int()

    def forwarded(self, request_id: int) -> Message:
        """The request as the target guild's inbox got it, once its pending entry is in guild state."""
        assert wait_until(lambda: any(r.forward_header.origin_message_id == request_id for r in self.remote.requests))
        message = next(r for r in self.remote.requests if r.forward_header.origin_message_id == request_id)
        saga_id = message.origin_guild_stack[-1].saga_id
        if message.origin_guild_stack[-1].reply_expected:
            assert wait_until(lambda: saga_id in self.gateway._pending), "the gateway sees the request pending"
        return message

    def state(self) -> JsonDict:
        return self.gateway.get_guild_state()

    def keys(self, prefix: str) -> List[str]:
        return [k for k in self.state() if k.startswith(prefix)]

    def shutdown(self) -> None:
        self.asking.shutdown()
        self.target.shutdown()


@pytest.fixture
def make_setup(database, org_id, caplog):
    caplog.set_level(logging.INFO)
    setups: List[Setup] = []

    def make(**kwargs) -> Setup:
        setup = Setup(database, org_id, **kwargs)
        setups.append(setup)
        return setup

    yield make
    for setup in setups:
        setup.shutdown()


def test_envoy_tracks_only_its_request_formats(make_setup):
    s = make_setup(deadline=30)
    request_id = s.ask("t1")
    notice_id = s.ask("n1", format="MyNotice", session_state={})

    request = s.forwarded(request_id)
    top = request.origin_guild_stack[-1]
    assert top.guild_id == s.asking.id and top.saga_id and top.reply_expected, "a tracked request is marked"

    pending = s.state()[get_pending_state_key(top.saga_id)]
    assert set(pending) == PENDING_FIELDS
    assert pending["envoy_id"] == "envoy"
    assert pending["target_guild"] == s.target.id
    assert pending["request_id"] == request_id
    assert pending["request_format"] == "MyStateRequest"
    assert pending["thread"] == [42]
    assert pending["priority"] == Priority.NORMAL.value
    assert pending["origin_guild_stack"] == [e.model_dump() for e in request.origin_guild_stack]
    assert abs(pending["forwarded_at"] - time.time()) < 30
    assert pending["reply_deadline_seconds"] == 30
    assert s.state()[get_saga_state_key(top.saga_id)] == {"turn": "t1"}

    notice = s.forwarded(notice_id)
    assert notice.origin_guild_stack == [GuildStackEntry(guild_id=s.asking.id)], "an untracked format is not marked"
    assert s.keys("g2g_pending.") == [get_pending_state_key(top.saga_id)]


def test_envoy_without_request_formats_tracks_nothing(make_setup):
    s = make_setup(deadline=0.2, request_formats=[])
    request = s.forwarded(s.ask("t1"))
    top = request.origin_guild_stack[-1]
    assert not top.reply_expected and top.saga_id, "forwarded as before: a saga for the session state, no mark"
    assert s.keys("g2g_pending.") == []

    s.remote.answer(request)
    assert wait_until(lambda: len(s.collector.got("MyStateResponse")) == 1)
    assert s.collector.got("MyStateResponse")[0].session_state == {"turn": "t1"}
    assert wait_until(lambda: not s.keys("g2g_saga."))
    assert s.keys("g2g_decided.") == [] and s.collector.got(REMOTE_REQUEST_FAILED_FORMAT) == []


def test_answer_decides_the_request(make_setup):
    s = make_setup(deadline=30)
    request = s.forwarded(s.ask("t1"))
    saga_id = request.origin_guild_stack[-1].saga_id

    s.remote.answer(request)
    assert wait_until(lambda: len(s.collector.got("MyStateResponse")) == 1)
    response = s.collector.got("MyStateResponse")[0]
    assert response.session_state == {"turn": "t1"}
    assert response.origin_guild_stack == []

    assert wait_until(lambda: get_decided_state_key(saga_id) in s.state())
    assert s.state()[get_decided_state_key(saga_id)]["outcome"] == "answered"
    assert get_pending_state_key(saga_id) not in s.state()
    assert get_saga_state_key(saga_id) not in s.state()


def test_target_down_fails_the_request_as_if_it_came_back(make_setup):
    s = make_setup()  # no deadline: only the runtime's answer can fail it
    request_id = s.ask("t1")
    request = s.forwarded(request_id)
    saga_id = request.origin_guild_stack[-1].saga_id

    s.remote.target_down(request)

    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)
    failure = s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)[0]
    payload = RemoteRequestFailed.model_validate(failure.payload)
    assert payload.reason == "target_down"
    assert payload.target_guild == s.target.id
    assert payload.request_format == "MyStateRequest"
    assert payload.detail == "the service isn't running"
    assert failure.in_response_to == request_id, "in reply to the request"
    assert failure.thread == [42], "on its thread"
    assert failure.session_state == {"turn": "t1"}, "with its session state restored"
    assert failure.origin_guild_stack == [], "with the stack an answer would have had"
    assert failure.sender.id == s.gateway.id

    assert wait_until(lambda: get_decided_state_key(saga_id) in s.state())
    assert s.state()[get_decided_state_key(saga_id)]["outcome"] == "target_down"
    assert not s.keys("g2g_pending.") and not s.keys("g2g_saga."), "pending entry and saga cleared"


def test_deadline_fails_the_request(make_setup):
    s = make_setup(deadline=0.3)
    request_id = s.ask("t1")
    s.forwarded(request_id)

    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)
    failure = s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)[0]
    assert failure.payload["reason"] == "deadline"
    assert failure.in_response_to == request_id
    assert failure.session_state == {"turn": "t1"}
    assert wait_until(lambda: len(s.keys("g2g_decided.")) == 1)
    assert s.state()[s.keys("g2g_decided.")[0]]["outcome"] == "deadline"


@pytest.mark.parametrize("answer_first", [True, False])
def test_answer_and_target_down_together_run_the_continuation_once(make_setup, caplog, answer_first):
    s = make_setup(deadline=30)
    request = s.forwarded(s.ask("t1"))

    if answer_first:
        s.remote.answer(request)
        s.remote.target_down(request)
    else:
        s.remote.target_down(request)
        s.remote.answer(request)

    assert wait_until(lambda: count_logged(caplog, "already decided") == 1), "the second one is dropped"
    assert wait_until(
        lambda: len(s.collector.got("MyStateResponse")) + len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) >= 1
    )
    if answer_first:
        assert len(s.collector.got("MyStateResponse")) == 1 and s.collector.got(REMOTE_REQUEST_FAILED_FORMAT) == []
    else:
        assert len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1 and s.collector.got("MyStateResponse") == []


def test_answer_after_the_deadline_is_dropped(make_setup, caplog):
    s = make_setup(deadline=0.3)
    request = s.forwarded(s.ask("t1"))
    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)

    s.remote.answer(request)
    assert wait_until(lambda: count_logged(caplog, "already decided (deadline)") == 1)
    assert s.collector.got("MyStateResponse") == [], "the continuation runs once"


def test_duplicate_and_second_answers_are_dropped(make_setup, caplog):
    s = make_setup(deadline=30)
    request = s.forwarded(s.ask("t1"))

    first = s.remote.answer(request, {"result": "first"})
    s.remote.publish(first)  # the same message delivered again
    s.remote.answer(request, {"result": "second"})

    assert wait_until(lambda: count_logged(caplog, "already decided (answered)") == 2)
    responses = s.collector.got("MyStateResponse")
    assert [r.payload for r in responses] == [{"result": "first"}]


def test_progress_restarts_the_deadline(make_setup):
    s = make_setup(deadline=1.0)
    request = s.forwarded(s.ask("t1"))
    started = time.time()

    last_progress = started
    for i in range(3):
        assert wait_until(lambda: time.time() >= started + 0.6 * (i + 1))
        s.remote.answer(request, {"step": i}, format="MyProgress")
        assert wait_until(lambda: len(s.collector.got("MyProgress")) == i + 1)
        last_progress = time.time()

    assert time.time() > started + 1.0 + 0.5, "past the deadline counted from the forward"
    assert s.collector.got(REMOTE_REQUEST_FAILED_FORMAT) == [], "progress started it again"
    assert all(p.session_state == {"turn": "t1"} for p in s.collector.got("MyProgress"))

    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)
    assert time.time() - last_progress >= 0.9, "a deadline's worth after the last progress"
    failure = s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)[0]
    assert failure.payload["reason"] == "deadline"
    assert failure.session_state == {"turn": "t1"}


def test_an_answer_in_parts_ends_at_the_first_one_not_running(make_setup, caplog):
    s = make_setup(deadline=30)
    request = s.forwarded(s.ask("t1"))
    saga_id = request.origin_guild_stack[-1].saga_id

    for n in (1, 2):
        s.remote.answer(request, {"part": n}, status=ProcessStatus.RUNNING)
        assert wait_until(lambda: len(s.collector.got("MyStateResponse")) == n)
        assert saga_id in s.gateway._pending, "still open"
    s.remote.answer(request, {"part": 3}, status=ProcessStatus.COMPLETED)
    assert wait_until(lambda: get_decided_state_key(saga_id) in s.state())
    s.remote.answer(request, {"part": 4}, status=ProcessStatus.RUNNING)
    assert wait_until(lambda: count_logged(caplog, "already decided (answered)") == 1)

    parts = s.collector.got("MyStateResponse")
    assert [p.payload["part"] for p in parts] == [1, 2, 3]
    assert all(p.session_state == {"turn": "t1"} for p in parts), "each part has the turn's context"
    assert get_saga_state_key(saga_id) not in s.state()


def test_an_answer_in_parts_restarts_the_deadline_and_can_still_fail(make_setup):
    s = make_setup(deadline=1.0)
    request = s.forwarded(s.ask("t1"))
    time.sleep(0.6)
    s.remote.answer(request, status=ProcessStatus.RUNNING)
    assert wait_until(lambda: len(s.collector.got("MyStateResponse")) == 1)
    part_at = time.time()

    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)
    assert time.time() - part_at >= 0.9, "a deadline's worth after the part"


def test_an_error_answer_ends_the_request(make_setup):
    s = make_setup(deadline=30)
    request = s.forwarded(s.ask("t1"))
    s.remote.answer(request, status=ProcessStatus.ERROR)
    assert wait_until(lambda: get_decided_state_key(request.origin_guild_stack[-1].saga_id) in s.state())


def test_a_tracked_request_leaves_without_the_asking_turns_status(make_setup):
    """The service's answers inherit the request's status, so ``running`` would keep the request open."""
    s = make_setup(deadline=30)
    sent = []
    for format in ("MyStateRequest", "MyNotice"):
        message = Message(
            id_obj=s.probe._generate_id(Priority.NORMAL),
            topics="outbound",
            sender=s.probe.get_agent_tag(),
            payload={"question": "q"},
            format=format,
            process_status=ProcessStatus.RUNNING,
        )
        s.probe._client.publish(message)
        sent.append(message.id)
    assert s.forwarded(sent[0]).process_status is None
    assert s.forwarded(sent[1]).process_status == ProcessStatus.RUNNING, "an untracked message goes as it is"


def kinds(s: Setup, agent_id: str) -> List[str]:
    return [m.payload["kind"] for m in s.collector.got(ACTIVITY) if m.payload["agent"]["id"] == agent_id]


@pytest.mark.parametrize("ending", ["answer", "target_down", "deadline"])
def test_the_requests_end_reports_its_agents_idle(make_setup, caplog, ending):
    s = make_setup(deadline=1.0 if ending == "deadline" else 30)
    request = s.forwarded(s.ask("t1"))
    s.remote.activity(request, "planner", "working")
    s.remote.activity(request, "planner", "idle")
    s.remote.activity(request, "analyst", "working")
    assert wait_until(lambda: kinds(s, "analyst") == ["working"])

    if ending == "answer":
        s.remote.answer(request, status=ProcessStatus.RUNNING)
        assert wait_until(lambda: len(s.collector.got("MyStateResponse")) == 1)
        assert kinds(s, "analyst") == ["working"], "a part of the answer isn't the end"
        s.remote.answer(request)
    elif ending == "target_down":
        s.remote.target_down(request)

    assert wait_until(lambda: kinds(s, "analyst") == ["working", "idle"])
    idle = s.collector.got(ACTIVITY)[-1]
    assert idle.payload["agent"] == {"id": "analyst", "name": "Analyst"}
    assert idle.session_state == {"turn": "t1"}
    s.remote.activity(request, "analyst", "idle")  # its own report, too late
    assert wait_until(lambda: count_logged(caplog, "already decided") == 1)
    assert kinds(s, "analyst") == ["working", "idle"]
    assert kinds(s, "planner") == ["working", "idle"], "one that had finished isn't reported again"
    assert s.gateway._active == {}


def test_an_agent_at_work_on_another_request_stays_working(make_setup):
    s = make_setup(deadline=30)
    first, second = s.forwarded(s.ask("t1")), s.forwarded(s.ask("t2"))
    for request in (first, second):
        s.remote.activity(request, "analyst", "working")
    assert wait_until(lambda: kinds(s, "analyst") == ["working"] * 2)

    s.remote.answer(first)
    assert wait_until(lambda: get_decided_state_key(first.origin_guild_stack[-1].saga_id) in s.state())
    assert kinds(s, "analyst") == ["working"] * 2
    s.remote.answer(second)
    assert wait_until(lambda: kinds(s, "analyst") == ["working", "working", "idle"])


def test_untracked_format_is_never_failed(make_setup, caplog):
    s = make_setup(deadline=0.2)
    notice = s.forwarded(s.ask("n1", format="MyNotice"))
    forwarded_at = time.time()

    # Even the runtime's answer for it is dropped: nothing waits for one.
    s.remote.target_down(notice)
    assert wait_until(lambda: count_logged(caplog, "dropped a RemoteRequestFailed") == 1)

    # A tracked request asked later fails by its deadline; the notice, forwarded before it, never does.
    s.forwarded(s.ask("t1"))
    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)
    assert time.time() > forwarded_at + 0.2
    failures = s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)
    assert [f.session_state for f in failures] == [{"turn": "t1"}]


def test_target_down_for_a_request_the_gateway_does_not_have_is_dropped(make_setup, caplog):
    s = make_setup(deadline=30)
    s.gateway.unknown_saga_grace_seconds = 0.3
    request = s.forwarded(s.ask("t1"))

    forged = [GuildStackEntry(guild_id=s.asking.id, saga_id="not-a-saga-of-ours", reply_expected=True)]
    s.remote.target_down(request, stack=forged)

    assert wait_until(lambda: count_logged(caplog, "for unknown saga not-a-saga-of-ours") == 1)
    assert s.collector.got(REMOTE_REQUEST_FAILED_FORMAT) == []
    assert request.origin_guild_stack[-1].saga_id in s.gateway._pending, "the real request is still pending"


def test_decision_record_is_removed(make_setup):
    s = make_setup(deadline=30)
    s.gateway.decided_retention_seconds = 0.5
    request = s.forwarded(s.ask("t1"))
    saga_id = request.origin_guild_stack[-1].saga_id

    s.remote.answer(request)
    assert wait_until(lambda: get_decided_state_key(saga_id) in s.state())
    assert wait_until(lambda: get_decided_state_key(saga_id) not in s.state()), "removed after the retention"
    assert saga_id not in s.gateway._decided


def test_restart_fails_overdue_requests_and_holds_replayed_answers_until_state_loads(make_setup, caplog):
    s = make_setup(deadline=0.5)
    request = s.forwarded(s.ask("t1"))
    forwarded_at = s.state()[get_pending_state_key(request.origin_guild_stack[-1].saga_id)]["forwarded_at"]

    old_gateway = s.gateway
    s.asking.remove_agent("gateway")
    assert old_gateway._stopped
    assert wait_until(lambda: time.time() > forwarded_at + 0.5 + 0.2), "the deadline passes while it is down"

    gateway: SlowLoadGateway = s.asking._add_local_agent(  # type: ignore
        gateway_spec(SlowLoadGateway, id="gateway2", returned_formats=["MyStateResponse"])
    )
    s.remote.answer(request)  # replayed into the inbox before the new gateway has loaded guild state
    assert wait_until(lambda: len(gateway._before_load) == 1), "held, not run"
    assert s.collector.got("MyStateResponse") == [] and s.collector.got(REMOTE_REQUEST_FAILED_FORMAT) == []

    gateway._arm_timer()  # lets it ask for guild state
    assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1), "overdue: failed at once"
    failure = s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)[0]
    assert failure.payload["reason"] == "deadline"
    assert failure.session_state == {"turn": "t1"}
    assert wait_until(lambda: count_logged(caplog, "already decided (deadline)") == 1), "the replayed answer is late"
    assert s.collector.got("MyStateResponse") == []


def test_restart_rebuilds_pending_requests_from_state(make_setup):
    s = make_setup(deadline=30)
    request = s.forwarded(s.ask("t1"))
    s.asking.remove_agent("gateway")

    gateway: GatewayAgent = s.asking._add_local_agent(  # type: ignore
        gateway_spec(id="gateway2", returned_formats=["MyStateResponse"])
    )
    assert wait_until(lambda: gateway._state_loaded)
    assert request.origin_guild_stack[-1].saga_id in gateway._pending

    s.remote.answer(request)
    assert wait_until(lambda: len(s.collector.got("MyStateResponse")) == 1)
    assert s.collector.got("MyStateResponse")[0].session_state == {"turn": "t1"}


# -- A -> B -> C ----------------------------------------------------------------------------------


class Worker(Agent):
    """B's agent: asks C for each request from A, and answers A from C's answer or failure."""

    def __init__(self):
        self.continuations: List[Message] = []

    @agent.processor(JsonDict, predicate=lambda self, msg: msg.format == "AskB")
    def ask_c(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        ctx.update_context({"asked_for": ctx.payload["question"]})
        ctx.send_dict({"question": ctx.payload["question"]}, format="AskC")

    @agent.processor(JsonDict, predicate=lambda self, msg: msg.format in (REMOTE_REQUEST_FAILED_FORMAT, "AnswerC"))
    def answer_a(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        self.continuations.append(ctx.message.model_copy(deep=True))
        outcome = "researched" if ctx.message.format == "AnswerC" else f"without research: {ctx.payload['reason']}"
        ctx.send_dict({"outcome": outcome, "asked_for": ctx.get_context().get("asked_for")}, format="AnswerB")


class InboxRecorder(BoundaryAgent):
    """Records every format that reaches a guild's inbox."""

    def __init__(self):
        self.formats: List[str] = []

    @property
    def subscribe_to_shared_inbox(self) -> bool:
        return True

    @agent.processor(
        JsonDict,
        predicate=lambda self, msg: bool(msg.topic_published_to and msg.topic_published_to.startswith("guild_inbox:")),
    )
    def record(self, ctx: BoundaryContext) -> None:
        self.formats.append(ctx.message.format)


def test_chain_failure_runs_the_middle_guilds_continuation(database, org_id):
    c = GuildBuilder(guild_name="C", guild_description="down").set_messaging(*BACKEND).bootstrap(database, org_id)
    remote_c: Remote = c._add_local_agent(  # type: ignore
        AgentBuilder(Remote).set_id("remote").set_name("Remote").set_description("r").build_spec()
    )

    to_c = RoutingRule(
        agent_type=Worker.get_qualified_class_name(),
        message_format="AskC",
        destination=RoutingDestination(topics="to_c"),
        route_times=-1,
    )
    b = (
        GuildBuilder(guild_name="B", guild_description="middle")
        .set_messaging(*BACKEND)
        .set_routes(RoutingSlip(steps=[to_c]))
        .bootstrap(database, org_id)
    )
    b_gateway: GatewayAgent = b._add_local_agent(  # type: ignore
        gateway_spec(input_formats=["AskB"], output_formats=["*"], returned_formats=["AnswerC"])
    )
    b._add_local_agent(
        AgentBuilder(EnvoyAgent)
        .set_id("envoy")
        .set_name("Envoy to C")
        .set_description("asks C")
        .set_properties(EnvoyAgentProps(target_guild=c.id, formats_to_forward=["AskC"], request_formats=["AskC"]))
        .add_additional_topic("to_c")
        .build_spec()
    )
    worker: Worker = b._add_local_agent(  # type: ignore
        AgentBuilder(Worker).set_id("worker").set_name("Worker").set_description("w").build_spec()
    )

    a = GuildBuilder(guild_name="A", guild_description="asks").set_messaging(*BACKEND).bootstrap(database, org_id)
    a_gateway: GatewayAgent = a._add_local_agent(gateway_spec(returned_formats=["AnswerB"]))  # type: ignore
    a._add_local_agent(
        AgentBuilder(EnvoyAgent)
        .set_id("envoy")
        .set_name("Envoy to B")
        .set_description("asks B")
        .set_properties(EnvoyAgentProps(target_guild=b.id, formats_to_forward=["AskB"], request_formats=["AskB"]))
        .add_additional_topic("outbound")
        .build_spec()
    )
    collector: Collector = a._add_local_agent(  # type: ignore
        AgentBuilder(Collector).set_id("collector").set_name("Collector").set_description("c").build_spec()
    )
    recorder: InboxRecorder = a._add_local_agent(  # type: ignore
        AgentBuilder(InboxRecorder).set_id("recorder").set_name("Recorder").set_description("r").build_spec()
    )
    probe: ProbeAgent = a._add_local_agent(  # type: ignore
        AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("p").build_spec()
    )
    try:
        assert wait_until(lambda: a_gateway._state_loaded and b_gateway._state_loaded)

        probe.publish_dict(
            topic="outbound", payload={"question": "q1"}, format="AskB", thread=[7], session_state={"turn": "a1"}
        )
        assert wait_until(lambda: len(remote_c.requests) == 1), "B asks C"
        ask_c = remote_c.requests[0]
        assert [e.guild_id for e in ask_c.origin_guild_stack] == [a.id, b.id]
        assert all(e.reply_expected for e in ask_c.origin_guild_stack)
        assert wait_until(lambda: ask_c.origin_guild_stack[-1].saga_id in b_gateway._pending)

        remote_c.target_down(ask_c)

        assert wait_until(lambda: len(worker.continuations) == 1), "C's failure runs B's continuation"
        continuation = worker.continuations[0]
        assert continuation.format == REMOTE_REQUEST_FAILED_FORMAT
        assert continuation.session_state == {"asked_for": "q1"}
        assert [e.guild_id for e in continuation.origin_guild_stack] == [a.id]

        assert wait_until(lambda: len(collector.got("AnswerB")) == 1), "B's reply reaches A"
        answer = collector.got("AnswerB")[0]
        assert answer.payload == {"outcome": "without research: target_down", "asked_for": "q1"}
        assert answer.session_state == {"turn": "a1"}
        assert recorder.formats == ["AnswerB"], "the RemoteRequestFailed itself never leaves B"
        assert collector.got(REMOTE_REQUEST_FAILED_FORMAT) == []
    finally:
        a.shutdown()
        b.shutdown()
        c.shutdown()


# -- the runtime's answer, as it publishes it ----------------------------------------------------


def test_golden_target_down_answer(database, org_id, monkeypatch):
    """The answer Forge publishes for a down service (the same golden file its own suite reads) fails the
    request it answers."""
    golden = Message.from_json(GOLDEN.read_text())
    top = golden.origin_guild_stack[-1]
    assert golden.sender == FORGE and golden.format == REMOTE_REQUEST_FAILED_FORMAT and top.reply_expected

    monkeypatch.setattr(envoy_module, "uuid", SimpleNamespace(uuid4=lambda: top.saga_id))
    s = Setup(
        database,
        org_id,
        request_formats=[golden.payload["request_format"]],
        asking_id=top.guild_id,
        target_id=golden.payload["target_guild"],
    )
    try:
        request_id = s.ask("g1", format=golden.payload["request_format"])
        forwarded = s.forwarded(request_id)
        assert forwarded.origin_guild_stack == golden.origin_guild_stack, "the stack Forge copies into its answer"

        s.remote.publish(golden)

        assert wait_until(lambda: len(s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)) == 1)
        failure = s.collector.got(REMOTE_REQUEST_FAILED_FORMAT)[0]
        assert RemoteRequestFailed.model_validate(failure.payload) == RemoteRequestFailed(**golden.payload)
        assert failure.in_response_to == request_id
        assert failure.thread == [42]
        assert failure.session_state == {"turn": "g1"}
        assert wait_until(lambda: s.state().get(get_decided_state_key(top.saga_id), {}).get("outcome") == "target_down")
    finally:
        s.shutdown()


def test_format_and_state_keys():
    assert REMOTE_REQUEST_FAILED_FORMAT == "rustic_ai.core.guild.g2g.models.RemoteRequestFailed"
    assert get_pending_state_key("x") == "g2g_pending.x"
    assert get_decided_state_key("x") == "g2g_decided.x"
    assert GuildStackEntry(guild_id="g").reply_expected is False
    assert RemoteRequestFailed(reason="something_new", target_guild="t", request_format="f").detail == ""
