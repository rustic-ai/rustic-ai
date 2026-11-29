"""The agent registry records the message type of every send, including values produced by calls.

Catalogs built from the registry use these types to describe what an agent emits, so a send whose value comes
from a method, a function or an annotated variable must still resolve to the payload class.
"""

from pydantic import BaseModel

from rustic_ai.core.guild.agent import Agent, ProcessContext, processor
from rustic_ai.core.guild.metaprog.agent_registry import AgentRegistry
from rustic_ai.core.utils import JsonDict
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name


class Reply(BaseModel):
    text: str


class Failure(BaseModel):
    reason: str


class Backend:
    def answer(self):  # deliberately unannotated: only the variable annotation says what it returns
        return Reply(text="ok")


def make_failure(reason: str) -> Failure:
    return Failure(reason=reason)


class AnnotatedSendsAgent(Agent):
    @processor(JsonDict, depends_on=["backend"])
    def from_annotated_variable(self, ctx: ProcessContext[JsonDict], backend: Backend) -> None:
        reply: Reply = backend.answer()
        ctx.send(reply)

    @processor(JsonDict, depends_on=["backend"])
    def from_string_annotation(self, ctx: ProcessContext[JsonDict], backend: Backend) -> None:
        reply: "Reply" = backend.answer()
        ctx.send(reply)

    @processor(JsonDict)
    def from_own_method(self, ctx: ProcessContext[JsonDict]) -> None:
        reply = self._reply()
        ctx.send(reply)
        ctx.send_error(self._failure("bad"))

    @processor(JsonDict)
    def from_module_function(self, ctx: ProcessContext[JsonDict]) -> None:
        ctx.send_error(make_failure("bad"))

    @processor(JsonDict)
    def from_constructor(self, ctx: ProcessContext[JsonDict]) -> None:
        ctx.send(Reply(text="direct"))

    @processor(JsonDict)
    def from_dict_format(self, ctx: ProcessContext[JsonDict]) -> None:
        ctx.send_dict({"text": "ok"}, format=get_qualified_class_name(Reply))

    def _reply(self) -> Reply:
        return Reply(text="ok")

    @staticmethod
    def _failure(reason: str) -> Failure:
        return Failure(reason=reason)


def sent_types(handler: str) -> set:
    entry = AgentRegistry.get_agent(get_qualified_class_name(AnnotatedSendsAgent))
    assert entry is not None
    calls = entry.message_handlers[handler].send_message_calls
    return {(call.call_type, call.message_type) for call in calls}


REPLY = get_qualified_class_name(Reply)
FAILURE = get_qualified_class_name(Failure)


def test_annotated_variable_is_resolved():
    assert sent_types("from_annotated_variable") == {("send", REPLY)}


def test_string_annotation_is_resolved():
    assert sent_types("from_string_annotation") == {("send", REPLY)}


def test_own_method_return_annotation_is_resolved():
    assert sent_types("from_own_method") == {("send", REPLY), ("send_error", FAILURE)}


def test_module_function_return_annotation_is_resolved():
    assert sent_types("from_module_function") == {("send_error", FAILURE)}


def test_constructor_is_still_resolved():
    assert sent_types("from_constructor") == {("send", REPLY)}


def test_dict_format_names_the_model():
    assert sent_types("from_dict_format") == {("send_dict", REPLY)}
