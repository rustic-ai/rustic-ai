import inspect
import re
import textwrap

from pydantic import ValidationError
import pytest

from rustic_ai.core.ui_protocol import types
from rustic_ai.core.ui_protocol.types import (
    CalendarEvent,
    CalendarFormat,
    FilterOperation,
    PerspectiveFormat,
    PromptsFormat,
    TableConfig,
    TableFilter,
    TableFormat,
    TableHeader,
    TableSort,
    TableSortOption,
    TextCarouselFormat,
    TextFormat,
)

# What Studio shows in a chat: `supportedElements.ts` in rustic-ui. Forge gives Studio the class name alone.
STUDIO_FORMATS = """
    AudioFormat CalendarFormat CanvasFormat CodeFormat FilesWithTextFormat FormFormat ImageFormat LayoutFormat
    LocationFormat MarkdownFormat MermaidFormat PerspectiveFormat PlotlyGraphFormat PromptsFormat QuestionFormat
    TableFormat TextCarouselFormat TextFormat VegaLiteFormat VideoFormat WeatherFormat
""".split()


@pytest.mark.parametrize("name", STUDIO_FORMATS)
def test_every_format_studio_shows_has_a_class(name):
    assert issubclass(getattr(types, name), types.DataFormat)


@pytest.mark.parametrize("name", STUDIO_FORMATS)
def test_the_examples_in_the_code_work(name):
    for example in re.findall(r"```python\n(.*?)```", inspect.getdoc(getattr(types, name)) or "", re.S):
        exec(textwrap.dedent(example), vars(types).copy())


# The payloads below are dumped the way an agent sends them, with a plain model_dump().


def test_the_new_formats_have_the_fields_studio_reads():
    carousel = TextCarouselFormat(items=[TextFormat(title="One", text="**1**")]).model_dump(exclude_none=True)
    assert carousel == {"items": [{"title": "One", "text": "**1**"}]}
    with pytest.raises(ValidationError):
        TextCarouselFormat(items=[])

    assert PromptsFormat(prompts=["More"]).model_dump(exclude_none=True) == {
        "prompts": ["More"],
        "position": "hoverOverInput",
    }


@pytest.mark.parametrize("table", [TableFormat, PerspectiveFormat])
def test_a_table_s_settings_reach_studio_under_the_names_it_reads(table):
    payload = table(
        data=[{"n": 1}],
        headers=[TableHeader(data_key="n", label="N")],
        config=TableConfig(
            group_by=["n"],
            split_by=["n"],
            sort=[TableSort(field="n", option=TableSortOption.DESC)],
            filter=[TableFilter(field="n", operation=FilterOperation.IN, value=[1, 2])],
            expansion_depth=1,
            date_columns=["n"],
        ),
    ).model_dump(exclude_none=True)
    assert payload["headers"] == [{"dataKey": "n", "label": "N"}]
    assert payload["config"] == {
        "groupBy": ["n"],
        "splitBy": ["n"],
        "sort": [["n", "desc"]],
        "filter": [["n", "in", [1, 2]]],
        "expansionDepth": 1,
        "dateColumns": ["n"],
    }
    assert table.model_validate(payload).model_dump(exclude_none=True) == payload
    as_objects = {"sort": [{"field": "n", "option": "desc"}]}
    assert TableConfig.model_validate(as_objects).model_dump(exclude_none=True) == {"sort": [["n", "desc"]]}


def test_an_all_day_event_reaches_studio_as_one():
    [event] = CalendarFormat(events=[CalendarEvent(start="2026-01-01", end="2026-01-02", is_all_day=True)]).model_dump(
        exclude_none=True
    )["events"]
    assert event["isAllDay"] is True
