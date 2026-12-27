import json

from pydantic import ValidationError
import pytest

from rustic_ai.core.ui_protocol.types import (
    LAYOUT_MAX_DEPTH,
    FormFormat,
    FormResponse,
    FormSchema,
    KeptPart,
    LayoutFormat,
    LayoutPart,
    LayoutPartUpdate,
    MermaidFormat,
    QuestionFormat,
    QuestionResponse,
    TableFormat,
    TextFormat,
    UpdateType,
    VegaLiteFormat,
)


def text(part_id, value="x", **kwargs):
    return LayoutPart.of(part_id, TextFormat(text=value), **kwargs)


def stack(parts, **kwargs):
    return LayoutFormat(update_id="a", arrangement="stack", parts=parts, **kwargs)


def nested(depth):
    """A part holding layouts nested `depth` levels down."""
    part = text("leaf")
    for level in range(depth):
        part = LayoutPart.layout(f"level-{level}", "stack", [part])
    return part


REFUSED = {
    "13 parts": lambda: stack([text(f"p{i}") for i in range(13)]),
    "no parts": lambda: stack([]),
    "one column": lambda: LayoutFormat(update_id="a", arrangement="columns", parts=[text("a")]),
    "four columns": lambda: LayoutFormat(update_id="a", arrangement="columns", parts=[text(c) for c in "abcd"]),
    "a duplicate id": lambda: stack([text("a"), text("a")]),
    "the same id in a nested layout": lambda: stack([LayoutPart.layout("in", "stack", [text("x")]), text("x")]),
    "widths of the wrong length": lambda: LayoutFormat(
        update_id="a", arrangement="columns", widths=[1], parts=[text("a"), text("b")]
    ),
    "a width of 4": lambda: LayoutFormat(
        update_id="a", arrangement="columns", widths=[4, 1], parts=[text("a"), text("b")]
    ),
    "widths on a stack": lambda: stack([text("a"), text("b")], widths=[1, 1]),
    "a tab with no label": lambda: LayoutFormat(update_id="a", arrangement="tabs", parts=[text("a")]),
    "a section with no label": lambda: LayoutFormat(update_id="a", arrangement="sections", parts=[text("a")]),
    "an image part": lambda: LayoutPart(id="a", format="ImageFormat", data={"src": "x"}),
    "a table part with a text's data": lambda: LayoutPart(id="a", format="TableFormat", data={"text": "x"}),
    "a part whose data has an updateId": lambda: LayoutPart(
        id="a", format="TextFormat", data={"text": "x", "updateId": "u"}
    ),
    "a chart that loads a link": lambda: LayoutPart.of("a", VegaLiteFormat(spec={"data": {"url": "http://x"}})),
    "41 parts in all": lambda: stack(
        [LayoutPart.layout(f"g{g}", "stack", [text(f"p{g}-{i}") for i in range(10)]) for g in range(4)]
    ),
    "nesting deeper than the limit": lambda: stack([nested(LAYOUT_MAX_DEPTH + 1)]),
    "a kept part in a first layout": lambda: stack([KeptPart(id="a")]),
    "a kept part with data": lambda: KeptPart(id="a", data={"text": "x"}),
    "a layout with no ID": lambda: LayoutFormat(arrangement="stack", parts=[text("a")]),
    "a complete layout marked append": lambda: stack([text("a")], update_type=UpdateType.APPEND),
    "an append to a diagram": lambda: LayoutPartUpdate.of(
        "a", "g", MermaidFormat(diagram="graph TD"), UpdateType.APPEND
    ),
    "a chart replace with data alone": lambda: LayoutPartUpdate.of(
        "a", "c", VegaLiteFormat(spec={"data": {"values": []}}), UpdateType.REPLACE
    ),
    "a chart update that loads a link": lambda: LayoutPartUpdate.of(
        "a", "c", VegaLiteFormat(spec={"data": {"url": "http://x"}}), UpdateType.APPEND
    ),
    "a part update to a form": lambda: LayoutPartUpdate.of(
        "a", "f", FormFormat(schema=FormSchema(properties={})), UpdateType.REPLACE
    ),
    "a part update to a question": lambda: LayoutPartUpdate.of(
        "a", "q", QuestionFormat(options=["Yes"]), UpdateType.REPLACE
    ),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_mistake_is_refused_when_the_object_is_built(name):
    with pytest.raises((ValidationError, ValueError)):
        REFUSED[name]()


def test_the_limits_themselves_are_accepted():
    stack([text(f"p{i}") for i in range(12)])
    stack([LayoutPart.layout(f"g{g}", "stack", [text(f"p{g}-{i}") for i in range(9)]) for g in range(4)])
    stack([nested(LAYOUT_MAX_DEPTH)])
    LayoutFormat(update_id="a", arrangement="columns", widths=[3, 1, 1], parts=[text(c) for c in "abc"])


def test_a_layout_is_sent_under_the_names_studio_reads():
    wire = LayoutFormat(
        update_id="a", title="T", arrangement="columns", widths=[2, 1], parts=[text("a"), text("b")]
    ).to_wire()

    assert wire == {
        "updateId": "a",
        "title": "T",
        "arrangement": "columns",
        "widths": [2, 1],
        "parts": [
            {"id": "a", "format": "TextFormat", "data": {"text": "x"}},
            {"id": "b", "format": "TextFormat", "data": {"text": "x"}},
        ],
    }
    assert LayoutFormat.model_validate(json.loads(json.dumps(wire))).to_wire() == wire


def test_a_nested_layout_is_a_part_with_no_id_of_its_own():
    wire = stack(
        [LayoutPart.layout("figures", "columns", [text("a"), text("b")], widths=[1, 2], title="Figures")]
    ).to_wire()

    assert wire["parts"][0] == {
        "id": "figures",
        "format": "LayoutFormat",
        "data": {
            "title": "Figures",
            "arrangement": "columns",
            "widths": [1, 2],
            "parts": [
                {"id": "a", "format": "TextFormat", "data": {"text": "x"}},
                {"id": "b", "format": "TextFormat", "data": {"text": "x"}},
            ],
        },
    }


def test_tabs_and_sections_carry_their_labels():
    wire = LayoutFormat(
        update_id="a",
        arrangement="sections",
        parts=[text("a", label="Evidence", open=True), text("b", label="Trace")],
    ).to_wire()

    assert [(p["label"], p.get("open")) for p in wire["parts"]] == [("Evidence", True), ("Trace", None)]


def test_a_part_carries_its_content_whole_defaults_included():
    """A form's schema says `type: object` by default, and Studio shows no fields without it."""
    ask = FormFormat(title="Settings", schema=FormSchema(properties={"target": {"type": "integer"}}))

    part = LayoutFormat(update_id="a", arrangement="stack", parts=[LayoutPart.of("controls", ask)]).to_wire()["parts"][
        0
    ]

    assert part["data"] == ask.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert part["data"]["schema"]["type"] == "object"
    assert "label" not in part and "open" not in part


def test_a_replacement_keeps_a_part_by_its_id_alone():
    wire = stack(
        [
            LayoutPart.layout("charts", "columns", [KeptPart(id="pressure"), KeptPart(id="bands")]),
            KeptPart(id="notes", label="Notes"),
            LayoutPart.of("stop-1", QuestionFormat(title="Stop pump 7?", options=["Stop the pump", "Keep it running"])),
        ],
        update_type=UpdateType.REPLACE,
    ).to_wire()

    assert wire["updateType"] == "replace"
    assert wire["parts"][0]["data"]["parts"] == [{"id": "pressure"}, {"id": "bands"}]
    assert wire["parts"][1] == {"id": "notes", "label": "Notes"}
    assert LayoutFormat.model_validate(wire).to_wire() == wire


def test_a_part_update_names_the_layout_and_the_part():
    update = LayoutPartUpdate.of("a", "alarms", TableFormat(data=[{"time": "10:09"}]), UpdateType.APPEND)

    assert update.to_wire() == {
        "updateId": "a",
        "partId": "alarms",
        "updateType": "append",
        "data": {"data": [{"time": "10:09"}]},
    }


def test_a_chart_replace_with_its_whole_spec_is_accepted():
    spec = {"mark": "line", "data": {"values": [{"t": 1}]}}
    update = LayoutPartUpdate.of("a", "c", VegaLiteFormat(spec=spec), UpdateType.REPLACE)

    assert update.to_wire()["data"] == {"spec": spec}


def test_a_diagram_can_be_replaced():
    update = LayoutPartUpdate.of("a", "g", MermaidFormat(diagram="graph TD; A-->B"), UpdateType.REPLACE)

    assert update.to_wire()["data"] == {"diagram": "graph TD; A-->B"}


def test_an_answer_says_which_layout_and_part_it_is_for():
    question = QuestionResponse.model_validate({"data": "Stop the pump", "inReplyTo": "a", "partId": "stop-1"})
    assert (question.data, question.in_reply_to, question.part_id) == ("Stop the pump", "a", "stop-1")

    form = FormResponse.model_validate({"data": {"case": "Overlap"}, "inReplyTo": "a", "partId": "controls-2"})
    assert (form.in_reply_to, form.part_id) == ("a", "controls-2")
    assert form.model_extra == {"data": {"case": "Overlap"}}


def test_an_answer_outside_a_layout_reads_as_before():
    assert QuestionResponse(data=4).model_dump(exclude_none=True) == {"data": 4}
    assert FormResponse(username="ada").model_dump(exclude_none=True) == {"username": "ada"}
