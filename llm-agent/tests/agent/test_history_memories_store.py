"""HistoryBasedMemoriesStore: the chain rendered as turns by who sent each message."""

import json
import random
from types import SimpleNamespace

from pydantic import BaseModel

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    FinishReason,
    ImageContentPart,
    ImageUrl,
    SystemMessage,
    TextContentPart,
    ToolMessage,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.depends.llm.tools_manager import ToolSpec
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    ForwardHeader,
    Message,
    ProcessEntry,
)
from rustic_ai.core.ui_protocol.types import TextFormat
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.gemstone_id import GemstoneGenerator
from rustic_ai.core.utils.priority import Priority
from rustic_ai.llm_agent.memories.history_memories_store import (
    HistoryBasedMemoriesStore,
    safe_name,
)
from rustic_ai.llm_agent.memories.queue_memories_store import QueueBasedMemoriesStore
from rustic_ai.llm_agent.tools.tools_manager_plugin import (
    ToolsManagerPlugin,
    ToolspecsListProvider,
)

GEN = GemstoneGenerator(7)
USER = AgentTag(id="user-1", name="Rohit")
PROXY = AgentTag(id="upa-user-1", name="Rohit")
A = AgentTag(id="debater_a", name="Debater A")
B = AgentTag(id="debater_b", name="Debater B")


class LookupParams(BaseModel):
    city: str


class LookupResult(BaseModel):
    city: str
    temperature_c: int


class Chain:
    """Builds a chain of messages the way agents hand them on: each received the one before."""

    def __init__(self):
        self.messages: list[Message] = []

    def add(self, sender: AgentTag, payload, fmt: str | None = None, forward_of: Message | None = None) -> Message:
        data = payload.model_dump() if isinstance(payload, BaseModel) else payload
        history = list(self.messages[-1].message_history) if self.messages else []
        msg_id = GEN.get_id(Priority.NORMAL)
        if self.messages:
            history.append(
                ProcessEntry(agent=sender, origin=self.messages[-1].id, result=msg_id.to_int(), processor="p")
            )
        message = Message(
            id_obj=msg_id,
            sender=sender,
            topics="t",
            payload=data,
            format=fmt or get_qualified_class_name(type(payload)),
            message_history=history,
            forward_header=(
                ForwardHeader(origin_message_id=forward_of.id, on_behalf_of=forward_of.sender) if forward_of else None
            ),
        )
        self.messages.append(message)
        return message

    def ctx(self, current: Message | None = None, upto: int | None = None):
        """The context of the next message: everything so far is its history."""
        received = self.messages if upto is None else self.messages[:upto]
        return SimpleNamespace(
            get_context=lambda: {"enriched_history": [m.to_json() for m in received]},
            message=current,
        )


def request(text: str) -> ChatCompletionRequest:
    return ChatCompletionRequest(messages=[UserMessage(content=text)])


def response(text: str | None, **message_fields) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        id="r",
        created=1,
        model="m",
        choices=[
            Choice(
                finish_reason=FinishReason.stop,
                index=0,
                message=AssistantMessage(content=text, **message_fields),
            )
        ],
    )


def agent(agent_id: str, wrappers=()):
    return SimpleNamespace(id=agent_id, config=SimpleNamespace(llm_request_wrappers=list(wrappers)))


def shape(messages):
    out = []
    for m in messages:
        if isinstance(m, ToolMessage):
            out.append(("tool", m.tool_call_id, m.content))
        elif isinstance(m, AssistantMessage) and m.tool_calls:
            out.append(("assistant", [(c.id, c.function.name, c.function.arguments) for c in m.tool_calls]))
        else:
            content = m.content if isinstance(m.content, str) else [p.text for p in m.content.root]
            out.append((str(getattr(m.role, "value", m.role)), getattr(m, "name", None), content))
    return out


def lookup_tools(*names: str):
    specs = [ToolSpec(name=name, description=name, parameter_class=LookupParams) for name in names]
    return ToolsManagerPlugin(toolset=ToolspecsListProvider(tools=specs))


def debate_chain():
    """User topic → A → B → A → B, each reply routed on as a one-message request."""
    chain = Chain()
    wrapper = chain.add(USER, {"text": "wrapped"}, fmt=get_qualified_class_name(Message))
    chain.add(PROXY, request("Cats or dogs?"))
    chain.add(A, request("a1"))
    chain.add(B, request("b1"))
    chain.add(A, request("a2"))
    return chain, wrapper


def preprocess(store, agent_, chain, current: Message, system="You debate."):
    req = ChatCompletionRequest.model_validate(current.payload)
    req = req.model_copy(update={"messages": [SystemMessage(content=system)] + req.messages})
    return store.preprocess(agent_, chain.ctx(current, upto=len(chain.messages) - 1), req, None)


def test_a_debater_sees_its_own_turns_as_its_own():
    chain, _ = debate_chain()
    current = chain.add(B, request("b2"))
    out = preprocess(HistoryBasedMemoriesStore(), agent("debater_a"), chain, current)
    assert shape(out.messages) == [
        ("system", None, "You debate."),
        ("user", "Rohit", "Cats or dogs?"),
        ("assistant", None, "a1"),
        ("user", "Debater_B", "b1"),
        ("assistant", None, "a2"),
        ("user", "Debater_B", "b2"),
    ]


def test_the_other_debater_sees_the_roles_swapped_and_runs_merged():
    chain, _ = debate_chain()
    current = chain.add(B, request("b2"))
    # Debater B answering a2: its history ends before its own b2.
    chain.messages.pop()
    current = chain.messages[-1]
    store = HistoryBasedMemoriesStore(merge_consecutive=True)
    out = preprocess(store, agent("debater_b"), chain, current)
    assert shape(out.messages) == [
        ("system", None, "You debate."),
        ("user", None, "Rohit: Cats or dogs?\n\nDebater_A: a1"),
        ("assistant", None, "b1"),
        ("user", "Debater_A", "a2"),
    ]


def test_since_user_message_leaves_an_earlier_debate_out():
    chain, _ = debate_chain()
    chain.add(USER, {"text": "wrapped"}, fmt=get_qualified_class_name(Message))
    chain.add(PROXY, request("Tea or coffee?"))
    current = chain.add(A, request("new a1"))
    out = preprocess(HistoryBasedMemoriesStore(since_user_message=True), agent("debater_b"), chain, current)
    assert shape(out.messages)[1:] == [("user", "Rohit", "Tea or coffee?"), ("user", "Debater_A", "new a1")]
    out = preprocess(HistoryBasedMemoriesStore(), agent("debater_b"), chain, current)
    assert ("user", "Rohit", "Cats or dogs?") in shape(out.messages)


def test_replies_by_sender_and_without_an_agent_id():
    chain = Chain()
    chain.add(PROXY, request("Why is the sky blue?"))
    chain.add(AgentTag(id="m1", name="Model 1"), response("Scattering.", reasoning_content="think"))
    chain.add(AgentTag(id="m2", name="Model 2"), response("Rayleigh."))
    chain.add(AgentTag(id="m2", name="Model 2"), response(None))
    recalled = HistoryBasedMemoriesStore().recall(agent("m1"), chain.ctx(), [])
    assert shape(recalled) == [
        ("user", "Rohit", "Why is the sky blue?"),
        ("assistant", None, "Scattering."),
        ("user", "Model_2", "Rayleigh."),
    ]
    assert recalled[1].reasoning_content is None
    anonymous = HistoryBasedMemoriesStore().recall(None, chain.ctx(), [])
    assert shape(anonymous)[1:] == [("assistant", "Model_1", "Scattering."), ("assistant", "Model_2", "Rayleigh.")]


def test_a_route_built_tool_pair_is_kept_and_the_tool_message_adds_nothing():
    # Todo: the route rebuilds the call and its result with id call_<tool message id>.
    chain = Chain()
    chain.add(PROXY, request("What's the weather in Paris?"))
    tool_msg = chain.add(A, LookupParams(city="Paris"))
    call_id = f"call_{tool_msg.id}"
    pair = {
        "messages": [
            {
                "role": "assistant",
                "content": "lookup",
                "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": call_id, "content": "21C"},
        ]
    }
    current = chain.add(AgentTag(id="tool", name="Tool"), pair, fmt=get_qualified_class_name(ChatCompletionRequest))
    out = preprocess(HistoryBasedMemoriesStore(), agent("debater_a", [lookup_tools("lookup")]), chain, current)
    assert shape(out.messages)[1:] == [
        ("user", "Rohit", "What's the weather in Paris?"),
        ("assistant", [(call_id, "lookup", "{}")]),
        ("tool", call_id, "21C"),
    ]


def test_a_tool_message_and_a_plain_reply_become_a_call_and_its_result():
    chain = Chain()
    chain.add(PROXY, request("What's the weather in Paris?"))
    tool_msg = chain.add(A, LookupParams(city="Paris"))
    call_id = f"call_{tool_msg.id}"
    tools = agent("debater_a", [lookup_tools("lookup")])

    # As the current request.
    current = chain.add(AgentTag(id="tool", name="Tool"), request("Tool result: 21C"))
    out = preprocess(HistoryBasedMemoriesStore(), tools, chain, current)
    assert shape(out.messages)[1:] == [
        ("user", "Rohit", "What's the weather in Paris?"),
        ("assistant", [(call_id, "lookup", json.dumps({"city": "Paris"}))]),
        ("tool", call_id, "Tool result: 21C"),
    ]

    # Recalled, with a typed reply, before the next request.
    chain.messages.pop()
    chain.add(AgentTag(id="tool", name="Tool"), LookupResult(city="Paris", temperature_c=21))
    chain.add(A, response("It's 21C."))
    recalled = HistoryBasedMemoriesStore().recall(tools, chain.ctx(), [])
    assert shape(recalled)[1:] == [
        ("assistant", [(call_id, "lookup", json.dumps({"city": "Paris"}))]),
        ("tool", call_id, json.dumps({"city": "Paris", "temperature_c": 21})),
        ("assistant", None, "It's 21C."),
    ]


def test_a_call_without_a_linked_result_is_dropped():
    chain = Chain()
    chain.add(PROXY, request("Weather?"))
    chain.add(A, LookupParams(city="Paris"))
    unlinked = chain.add(AgentTag(id="tool", name="Tool"), request("late"))
    unlinked.message_history[-1].origin = 1  # answers something else
    recalled = HistoryBasedMemoriesStore().recall(agent("debater_a", [lookup_tools("lookup")]), chain.ctx(), [])
    assert shape(recalled) == [("user", "Rohit", "Weather?"), ("user", "Tool", "late")]


def test_a_format_two_tools_share_is_not_a_call():
    chain = Chain()
    chain.add(PROXY, request("Weather?"))
    chain.add(A, LookupParams(city="Paris"))
    chain.add(AgentTag(id="tool", name="Tool"), request("21C"))
    recalled = HistoryBasedMemoriesStore().recall(
        agent("debater_a", [lookup_tools("lookup", "forecast")]), chain.ctx(), []
    )
    assert shape(recalled) == [("user", "Rohit", "Weather?"), ("user", "Tool", "21C")]


def test_forwards_are_one_turn_by_their_author_and_equal_words_stay_two():
    chain = Chain()
    wrapper = chain.add(USER, {"text": "x"}, fmt=get_qualified_class_name(Message))
    chain.add(PROXY, request("Hello"), forward_of=wrapper)
    chain.add(A, request("I agree."))
    chain.add(B, request("I agree."))
    recalled = HistoryBasedMemoriesStore().recall(agent("debater_a"), chain.ctx(), [])
    assert shape(recalled) == [
        ("user", "Rohit", "Hello"),
        ("assistant", None, "I agree."),
        ("user", "Debater_B", "I agree."),
    ]
    assert recalled[0].name == "Rohit"


def test_a_request_forwarded_on_the_users_behalf_is_theirs():
    # A scope agent's route passes the user's request on, marked as forwarded on the user proxy's behalf.
    sorter = AgentTag(id="request_sorter", name="Request Sorter")
    chain = Chain()
    wrapper = chain.add(USER, {"text": "x"}, fmt=get_qualified_class_name(Message))
    asked = chain.add(PROXY, request("Add milk"), forward_of=wrapper)
    current = chain.add(sorter, request("Add milk"), forward_of=asked)
    out = preprocess(HistoryBasedMemoriesStore(), agent("orchestrator"), chain, current, system="You track tasks.")
    assert shape(out.messages) == [("system", None, "You track tasks."), ("user", "Rohit", "Add milk")]

    # Later, with the chain as its history, the request is one turn, the user's.
    chain.add(AgentTag(id="orchestrator", name="Orchestrator"), request("Added."))
    recalled = HistoryBasedMemoriesStore().recall(agent("orchestrator"), chain.ctx(), [])
    assert shape(recalled) == [("user", "Rohit", "Add milk"), ("assistant", None, "Added.")]


def test_a_repeated_answer_is_kept():
    chain = Chain()
    chain.add(PROXY, request("yes"))
    chain.add(A, response("Sure?"))
    chain.add(PROXY, request("yes"))
    recalled = HistoryBasedMemoriesStore().recall(agent("debater_a"), chain.ctx(), [])
    assert [m.content for m in recalled] == ["yes", "Sure?", "yes"]


def test_history_out_of_order_is_put_in_chain_order():
    # Ids don't give the order: messages sent in the same millisecond sort by machine id.
    chain, _ = debate_chain()
    current = chain.add(B, request("b2"))
    entries = chain.ctx(current, upto=len(chain.messages) - 1).get_context()["enriched_history"]
    random.Random(3).shuffle(entries)
    shuffled = SimpleNamespace(get_context=lambda: {"enriched_history": entries}, message=current)
    recalled = HistoryBasedMemoriesStore().recall(agent("debater_a"), shuffled, [])
    assert [m.content for m in recalled] == ["Cats or dogs?", "a1", "b1", "a2"]


def test_own_turns_are_text_only_and_other_text_messages_are_turns():
    chain = Chain()
    image = ImageContentPart(image_url=ImageUrl(url="https://e.org/i.png"))
    own = ChatCompletionRequest(
        messages=[UserMessage(content=ArrayOfContentParts(root=[TextContentPart(text="look"), image]))]
    )
    chain.add(A, own)
    chain.add(AgentTag(id="checker", name="Fact Checker"), TextFormat(text="Checked."))
    recalled = HistoryBasedMemoriesStore().recall(agent("debater_a"), chain.ctx(), [])
    assert shape(recalled) == [("assistant", None, "look"), ("user", "Fact_Checker", "Checked.")]


def test_names_are_ones_providers_accept():
    assert safe_name("Debater 1") == "Debater_1"
    assert safe_name(" a<b>|c/d\\e ") == "a_b_c_d_e"
    assert safe_name("x" * 80) == "x" * 64
    assert safe_name("   ") is None


def test_recalled_requests_keep_their_names_and_drop_system_messages():
    chain = Chain()
    chain.add(
        PROXY,
        ChatCompletionRequest(messages=[SystemMessage(content="old"), UserMessage(content="hi", name="Guest")]),
    )
    recalled = HistoryBasedMemoriesStore().recall(agent("debater_a"), chain.ctx(), [])
    assert shape(recalled) == [("user", "Guest", "hi")]


def test_every_store_puts_recalled_turns_after_the_system_prompt():
    store = QueueBasedMemoriesStore(memory_size=4)
    store.remember(None, None, UserMessage(content="earlier"))
    req = ChatCompletionRequest(messages=[SystemMessage(content="sys"), UserMessage(content="now")])
    out = store.preprocess(None, None, req, None)
    assert [m.content for m in out.messages] == ["sys", "earlier", "now"]
