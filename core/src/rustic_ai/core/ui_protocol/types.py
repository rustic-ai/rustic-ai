"""
Message format types for UI components.

These types correspond to the message formats used in the Rustic UI component library.
Please use only formats that extend DataFormat, VisualizationFormat or MediaFormat.
For more examples and detailed explanations, check out the [Storybook documentation](https://rustic-ai.github.io/rustic-ui-components).
"""

from enum import Enum
from typing import Any, Dict, Literal, Optional, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel

from rustic_ai.core.agents.commons.media import MediaLink


class UpdateType(str, Enum):
    APPEND = "append"
    REPLACE = "replace"


class DataFormat(BaseModel):
    """Base class for all message data formats."""

    model_config = ConfigDict(
        alias_generator=to_camel, serialize_by_alias=True, validate_by_name=True, validate_by_alias=True
    )
    title: Optional[str] = None
    description: Optional[str] = None
    update_id: Optional[str] = Field(default=None)
    update_type: Optional[UpdateType] = Field(None)


class VisualizationFormat(DataFormat):
    """Base class for visual components that need accessibility support.
    Please use the following formats: LocationFormat, ImageFormat, MermaidFormat,
    PlotlyGraphFormat, VegaLiteFormat, TableFormat, PerspectiveFormat.
    """

    alt: Optional[str] = None


class TextFormat(DataFormat):
    """Format for displaying plain text messages.

    Rustic Studio shows the text as written: markdown is not rendered. To show
    markdown, such as a model's answer, send a `MarkdownFormat`.
    Forge already shows a `ChatCompletionResponse` sent to the chat as markdown.

    Example:
        ```python
        text_msg = TextFormat(
            text="Hello, this is a plain text message!",
            title="Greeting"
        )
        ```
    """

    text: str


class MarkdownFormat(DataFormat):
    """Format for displaying text written in markdown, such as a model's answer.

    Example:
        ```python
        markdown_msg = MarkdownFormat(
            text="## Results\\n\\n- **North**: up 4%\\n- **South**: down 1%",
            title="Weekly summary"
        )
        ```
    """

    text: str


class TextCarouselFormat(DataFormat):
    """Format for texts shown one at a time, with buttons to move between them. Each text can use markdown.

    Example:
        ```python
        carousel = TextCarouselFormat(
            title="Options",
            items=[
                TextFormat(title="Option 1", text="Expand the **Dallas** plant."),
                TextFormat(title="Option 2", text="Buy a smaller company.")
            ]
        )
        ```
    """

    items: list[TextFormat] = Field(min_length=1)


class PromptsFormat(DataFormat):
    """Format for prompts the user can click to send. A title or description isn't shown.

    Example:
        ```python
        prompts = PromptsFormat(prompts=["Tell me more", "Show the sources"])
        ```
    """

    prompts: list[str]
    position: Literal["inConversation", "hoverOverInput"] = "hoverOverInput"
    """Among the chat's messages, or above the input. Above the input, they show only while they are the last message."""


class FileData(BaseModel):
    """Represents file information with name and URL.
    Please use the following format: FilesWithTextFormat.
    """

    name: Optional[str] = None
    url: Optional[str] = None
    media_link: Optional[MediaLink] = Field(default=None, alias="mediaLink")
    model_config = ConfigDict(serialize_by_alias=True)

    @model_validator(mode="after")
    def validate_file_source(self):
        has_name_and_url = self.name is not None and self.url is not None
        has_media_link = self.media_link is not None

        if not has_name_and_url and not has_media_link:
            raise ValueError("Either both 'name' and 'url' must be provided, or 'media_link' must be provided")

        return self


class FilesWithTextFormat(DataFormat):
    """Format for messages containing files with optional text. Used in the Multipart component.

    Example:
        ```python
        files = FilesWithTextFormat(
            files=[
                FileData(name="document.pdf", url="https://example.com/doc.pdf"),
                FileData(name="image.jpg", url="https://example.com/img.jpg")
            ],
            text="Please review these attached files",
        )
        ```
    """

    files: list[FileData]
    text: Optional[str]


class QuestionFormat(DataFormat):
    """Format for the question component.

    Examples:
        String options:
        ```python
        question = QuestionFormat(
            options=["Option A", "Option B", "Option C"],
            title="Survey Question",
            description="Please select your preferred option"
        )
        ```

        Number options:
        ```python
        rating = QuestionFormat(
            options=[1, 2, 3, 4, 5],
            title="Rate this service",
            description="How would you rate your experience?"
        )
        ```
    """

    options: list[Union[str, int]]


class QuestionResponse(BaseModel):
    """Response data for a question format.

    Examples:
        String response:
        ```python
        response = QuestionResponse(data="Option A")
        ```

        Number response:
        ```python
        rating_response = QuestionResponse(data=4)
        ```
    """

    model_config = ConfigDict(
        alias_generator=to_camel, serialize_by_alias=True, validate_by_name=True, validate_by_alias=True
    )

    data: Union[str, int]
    in_reply_to: Optional[str] = None
    """What was answered: the message's ID, or the layout's `update_id` for a question inside a layout."""
    part_id: Optional[str] = None
    """The `id` of the answered part, for a question inside a layout."""


class FormSchema(BaseModel):
    """JSON schema definition for dynamic forms. Please use the following format: FormFormat."""

    type: str = "object"
    properties: Dict[str, JsonValue]
    required: list[str] = []


class FormFormat(DataFormat):
    """Format for dynamic form components based on JSON schema.

    Example:
        ```python
        form = FormFormat(
            schema_=FormSchema(
                properties={
                    "username": {"type": "string", "title": "Username"},
                    "password": {"type": "string", "title": "Password"}
                },
                required=["username", "password"]
            ),
            title="Login Form"
        )
        ```
    """

    schema_: FormSchema = Field(alias="schema")
    model_config = ConfigDict(serialize_by_alias=True)


class FormResponse(BaseModel):
    """Response data for form submissions with flexible field structure.

    Example:
        ```python
        response = FormResponse(username="john_doe", password="secret123")
        ```
    """

    model_config = ConfigDict(
        extra="allow",
        arbitrary_types_allowed=True,
        alias_generator=to_camel,
        serialize_by_alias=True,
        validate_by_name=True,
        validate_by_alias=True,
    )

    in_reply_to: Optional[str] = None
    """What was answered: the message's ID, or the layout's `update_id` for a form inside a layout."""
    part_id: Optional[str] = None
    """The `id` of the answered part, for a form inside a layout."""


class CodeFormat(DataFormat):
    """Format for displaying syntax-highlighted code snippets.

    Example:
        ```
        code_snippet = CodeFormat(
            code='def hello_world():\\n    print("Hello, World!")',
            language="Python",
            title="Python Function",
            description="A simple hello world function"
        )
        ```
    """

    code: str
    language: str


class CalendarEvent(BaseModel):
    """Represents a single calendar event with date, time, and details.

    Please use the following format: CalendarFormat.
    """

    start: str
    end: str
    location: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    is_all_day: Optional[bool] = Field(default=None, alias="isAllDay")
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True, validate_by_alias=True)


class CalendarFormat(DataFormat):
    """Format for displaying calendar events and schedules.

    Example:
        ```python
        calendar = CalendarFormat(
            events=[
                CalendarEvent(
                    start="2024-03-15T09:00:00Z",
                    end="2024-03-15T10:00:00Z",
                    title="Morning Standup"
                ),
                CalendarEvent(
                    start="2024-03-15T14:00:00Z",
                    end="2024-03-15T15:00:00Z",
                    title="Client Call"
                )
            ],
            title="Weekly Schedule"
        )
        ```
    """

    events: list[CalendarEvent]


class LocationFormat(VisualizationFormat):
    """Format for displaying geographic locations on maps.

    Example:
        ```python
        location = LocationFormat(
            longitude=-122.4194,
            latitude=37.7749,
            title="San Francisco Office",
            description="Our main headquarters location",
            alt="Map showing San Francisco office location"
        )
        ```
    """

    longitude: float
    latitude: float


class ImageFormat(VisualizationFormat):
    """Format for displaying images with optional sizing.

    Example:
    Using src URL directly:
    ```
    image = ImageFormat(
        src="https://example.com/image.jpg",
        alt="Product screenshot showing the main dashboard",
        title="Dashboard Screenshot"
    )
    ```

    Using MediaLink object:
        ```
        image = ImageFormat(
            media_link=MediaLink(
                name="product_screenshot.jpg",
                url="product_screenshot.jpg",
                on_filesystem=True
            ),
            alt="Product screenshot showing the main dashboard",
            title="Dashboard Screenshot",
        )
        ```
    """

    src: Optional[str] = None
    media_link: Optional[MediaLink] = Field(default=None, alias="mediaLink")
    width: Optional[int] = None
    height: Optional[int] = None
    model_config = ConfigDict(serialize_by_alias=True)

    @model_validator(mode="after")
    def validate_image_source(self):
        if not self.src and not self.media_link:
            raise ValueError("Either 'src' or 'media_link' must be provided")
        return self


class MermaidFormat(VisualizationFormat):
    """Format for displaying Mermaid diagrams.

    Please write the diagram following the guidelines in the Mermaid documentation: https://mermaid.js.org/intro/
    Examples:
        Class diagram:
        ```
        class_diagram = MermaidFormat(
            diagram="classDiagram\\n   Animal <|-- Duck\\n   Animal <|-- Fish\\n   Animal <|-- Zebra\\n   "
                    "Animal : +int age\\n   Animal : +String gender\\n   Animal: +isMammal()\\n   Animal: +mate()\\n   "
                    "class Duck{\\n     +String beakColor\\n     +swim()\\n     +quack()\\n   }\\n   "
                    "class Fish{\\n     -int sizeInFeet\\n     -canEat()\\n   }\\n   "
                    "class Zebra{\\n     +bool is_wild\\n     +run()\\n   }",
            title="Animal Class Hierarchy",
            alt="Class diagram showing animal inheritance structure"
        )
        ```

        Flowchart diagram:
        ```
        flowchart = MermaidFormat(
            diagram=r'''flowchart TD
               A[Christmas] -->|Get money| B(Go shopping)
               B --> C{Let me think}
               C -->|One| D[Laptop]
               C -->|Two| E[iPhone]
               C -->|Three| F[fa:fa-car Car]
               ''',
            title="Christmas Shopping Decision",
            alt="Flowchart showing Christmas shopping decision process"
        )
        ```
    """

    diagram: str
    config: Optional[Dict[str, JsonValue]] = None


class PlotlyGraphFormat(VisualizationFormat):
    """Format for displaying Plotly interactive graphs and charts.

    Please write the plot_params following the guidelines in the Plotly documentation: https://plotly.com/javascript/

    Example:
        Grouped bar chart:
        ```python
        sales_report = PlotlyGraphFormat(
            plot_params={
                "data": [
                    {
                        "marker": {
                            "color": "rgb(49,130,189)",
                            "opacity": 0.7
                        },
                        "name": "Primary Product",
                        "type": "bar",
                        "x": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
                        "y": [20, 14, 25, 16, 18, 22, 19, 15, 12, 16, 14, 17]
                    },
                    {
                        "marker": {
                            "color": "rgb(204,204,204)",
                            "opacity": 0.5
                        },
                        "name": "Secondary Product",
                        "type": "bar",
                        "x": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
                        "y": [19, 14, 22, 14, 16, 19, 15, 14, 10, 12, 12, 16]
                    }
                ],
                "layout": {
                    "barmode": "group",
                    "title": "2013 Sales Report",
                    "xaxis": {
                        "autorange": True,
                        "range": [-0.5, 11.5],
                        "tickangle": -45,
                        "type": "category"
                    },
                    "yaxis": {
                        "autorange": True,
                        "range": [0, 26.31578947368421],
                        "type": "linear"
                    }
                }
            },
            title="Annual Sales Comparison",
            alt="Grouped bar chart comparing primary and secondary product sales across 12 months"
        )
        ```
    """

    plot_params: Dict[str, JsonValue] = Field(alias="plotParams")
    model_config = ConfigDict(serialize_by_alias=True)


class VegaLiteFormat(VisualizationFormat):
    """Format for displaying Vega-Lite visualizations.

    Please write the spec following the guidelines in the Vega-Lite documentation: https://vega.github.io/vega-lite/docs/
    Examples:
        Bar chart with inline data:
        ```python
        bar_chart = VegaLiteFormat(
            spec={
                "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
                "data": {
                    "values": [
                        {"a": "A", "b": 28},
                        {"a": "B", "b": 55},
                        {"a": "C", "b": 43},
                        {"a": "D", "b": 91},
                        {"a": "E", "b": 81},
                    ]
                },
                "encoding": {
                    "x": {
                        "axis": {
                            "labelAngle": 0
                        },
                        "field": "a",
                        "type": "nominal"
                    },
                    "y": {
                        "field": "b",
                        "type": "quantitative"
                    }
                },
                "height": "container",
                "mark": "bar",
                "width": "container"
            },
            theme={
                "light": "quartz",
                "dark": "dark"
            },
            title="Data Visualization",
            alt="Bar chart showing categorical data with values from A to E"
        )
        ```

        Chart with data from URL:
        ```
        url_chart = VegaLiteFormat(
            spec={
                "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
                "data": {
                    "url": "https://raw.githubusercontent.com/vega/vega-datasets/master/data/cars.json"
                },
                "mark": "point",
                "encoding": {
                    "x": {"field": "Horsepower", "type": "quantitative"},
                    "y": {"field": "Miles_per_Gallon", "type": "quantitative"},
                    "color": {"field": "Origin", "type": "nominal"}
                }
            },
            theme={
                "light": "quartz",
                "dark": "dark"
            },
            title="Cars Dataset Scatter Plot",
            alt="Scatter plot showing relationship between horsepower and miles per gallon"
        )
        ```
    """

    spec: Dict[str, JsonValue]
    theme: Optional[Dict[str, Optional[str]]] = None
    options: Optional[Dict[str, JsonValue]] = None


class TableHeader(BaseModel):
    """Configuration for table column headers.

    Please use the following format: TableFormat.
    """

    data_key: str = Field(alias="dataKey")
    label: Optional[str] = None
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True, validate_by_alias=True)


class TableSortOption(str, Enum):
    """Enumeration of available table sorting options."""

    ASC = "asc"
    DESC = "desc"
    COL_ASC = "col asc"
    COL_DESC = "col desc"


class TableAggregateOption(str, Enum):
    """Enumeration of available table aggregation functions."""

    ABS_SUM = "abs sum"
    AND = "and"
    ANY = "any"
    AVG = "avg"
    COUNT = "count"
    DISTINCT_COUNT = "distinct count"
    DISTINCT_LEAF = "distinct leaf"
    DOMINANT = "dominant"
    FIRST = "first"
    HIGH = "high"
    LAST = "last"
    LOW = "low"
    OR = "or"
    MEDIAN = "median"
    PCT_SUM_PARENT = "pct sum parent"
    PCT_SUM_GRAND_TOTAL = "pct sum grand total"
    STDDEV = "stddev"
    SUM = "sum"
    SUM_ABS = "sum abs"
    SUM_NOT_NULL = "sum not null"
    UNIQUE = "unique"
    VAR = "var"


class FilterOperation(str, Enum):
    """Enumeration of available table filter operations."""

    LT = "<"
    GT = ">"
    LTE = "<="
    GTE = ">="
    EQ = "=="
    NEQ = "!="
    IS_NULL = "is null"
    IS_NOT_NULL = "is not null"
    IN = "in"
    NOT_IN = "not in"
    BEGINS_WITH = "begins with"
    CONTAINS = "contains"


class _TableTuple(BaseModel):
    """A model the chat reads as a list of its values, in the order of its fields. It's read in either form."""

    @model_validator(mode="before")
    @classmethod
    def _from_list(cls, value: Any) -> Any:
        return dict(zip(cls.model_fields, value)) if isinstance(value, (list, tuple)) else value

    @model_serializer
    def _to_list(self) -> list[Any]:
        return [getattr(self, name) for name in type(self).model_fields]


class TableSort(_TableTuple):
    """Configuration for table column sorting.

    Please use the following format: TableFormat.
    """

    field: str
    option: TableSortOption


class TableFilter(_TableTuple):
    """Configuration for table data filtering.

    Please use the following format: TableFormat.
    """

    field: str
    operation: FilterOperation
    value: Union[str, int, float, bool, list[Union[str, int, float, bool]]]


class TableConfig(BaseModel):
    """Advanced configuration for table display and data processing.

    Please use the following format: TableFormat.
    """

    columns: Optional[list[str]] = None
    group_by: Optional[list[str]] = Field(default=None, alias="groupBy")
    split_by: Optional[list[str]] = Field(default=None, alias="splitBy")
    aggregates: Optional[Dict[str, TableAggregateOption]] = None
    sort: Optional[list[TableSort]] = None
    filter: Optional[list[TableFilter]] = None
    expansion_depth: Optional[int] = Field(default=None, alias="expansionDepth")
    date_columns: Optional[list[str]] = Field(default=None, alias="dateColumns")
    date_style: Optional[Literal["full", "long", "medium", "short", "disabled"]] = Field(
        default=None, alias="dateStyle"
    )
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True, validate_by_alias=True)


class TableFormat(VisualizationFormat):
    """Format for displaying a table. `PerspectiveFormat` shows the same data in a table the user can regroup and chart.
    Note: Headers are used in the basic table to set the order of columns and assign labels and can also be used to limit which columns are shown.

    Examples:
        Basic table with headers:
        ```python
        table = TableFormat(
            data=[
                {"name": "John Doe", "age": 30, "department": "Engineering"},
                {"name": "Jane Smith", "age": 25, "department": "Design"},
                {"name": "Bob Johnson", "age": 35, "department": "Engineering"}
            ],
            headers=[
                TableHeader(data_key="name", label="Full Name"),
                TableHeader(data_key="age", label="Age"),
                TableHeader(data_key="department", label="Department")
            ],
            title="Employee Directory"
        )
        ```

        Perspective table with pivot configuration:
        ```python
        perspective_table = TableFormat(
            data=[
                {"region": "North", "state": "CA", "category": "Tech", "subCategory": "Laptops", "sales": 1000, "profit": 200},
                {"region": "North", "state": "CA", "category": "Tech", "subCategory": "Phones", "sales": 800, "profit": 150},
                {"region": "South", "state": "TX", "category": "Office", "subCategory": "Chairs", "sales": 600, "profit": 120},
                {"region": "South", "state": "FL", "category": "Office", "subCategory": "Desks", "sales": 900, "profit": 180}
            ],
            config=TableConfig(
                aggregates={"profit": TableAggregateOption.ANY, "sales": TableAggregateOption.ANY},
                columns=["sales", "profit"],
                group_by=["region", "state"],
                split_by=["category", "subCategory"]
            ),
            title="Sales Analysis Pivot"
        )
        ```
        For more information about how to set the config for PerspectiveViz component,
        please refer to the official documentation: https://perspective.finos.org/.
    """

    data: list[Dict[str, Union[str, int, float]]]
    headers: Optional[list[TableHeader]] = None
    config: Optional[TableConfig] = None


class PerspectiveFormat(TableFormat):
    """Format for displaying a large table that the user can group, filter and turn into a chart.

    Example:
        ```python
        sales = PerspectiveFormat(
            data=[
                {"region": "North", "state": "CA", "sales": 1000},
                {"region": "South", "state": "TX", "sales": 600}
            ],
            config=TableConfig(columns=["sales"], group_by=["region", "state"]),
            title="Sales"
        )
        ```
    """


class MediaFormat(DataFormat):
    """Base format for media content (audio/video) with optional captions and transcripts.

    Please use the following formats: AudioFormat, VideoFormat.
    """

    src: Optional[str] = None
    media_link: Optional[MediaLink] = Field(default=None, alias="mediaLink")
    captions: Optional[str] = None
    transcript: Optional[str] = None
    model_config = ConfigDict(serialize_by_alias=True)

    @model_validator(mode="after")
    def validate_image_source(self):
        if not self.src and not self.media_link:
            raise ValueError("Either 'src' or 'media_link' must be provided")
        return self


class AudioFormat(MediaFormat):
    """Format for audio content playback.

    Example:
        ```python
        audio = AudioFormat(
            src="https://example.com/podcast.mp3",
            transcript="Welcome to our weekly podcast...",
            title="Weekly Tech Podcast"
        )
        ```
    """

    pass


class VideoFormat(MediaFormat):
    """Format for video content with optional poster image.

    Example:
        ```python
        video = VideoFormat(
            src="https://example.com/training.mp4",
            poster="https://example.com/poster.jpg",
            captions="https://example.com/captions.vtt",
            title="Training Video"
        )
        ```
    """

    poster: Optional[str] = None


class Weather(BaseModel):
    """Represents weather data for a specific timestamp.

    Please use the following format: WeatherFormat.
    """

    timestamp: int
    temp: Dict[str, Union[int, float]]
    weather_icon: Dict[str, str] = Field(alias="weatherIcon")
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True, validate_by_alias=True)


class WeatherFormat(DataFormat):
    """Format for displaying weather information and forecasts.

    Example:
        ```python
        weather_forecast = WeatherFormat(
            weather=[
                Weather(
                    timestamp=1640995200,
                    temp={"low": 15, "high": 25, "current": 22},
                    weather_icon={"icon": "sunny", "description": "Clear sky"}
                ),
                Weather(
                    timestamp=1641081600,
                    temp={"low": 12, "high": 20},
                    weather_icon={"icon": "cloudy", "description": "Partly cloudy"}
                )
            ],
            location="San Francisco, CA",
            units="metric",
            title="5-Day Weather Forecast"
        )
        ```
    """

    weather: list[Weather]
    location: str
    units: Literal["metric", "imperial"]


class CanvasFormat(DataFormat):
    """Format for canvas component that can hold any component type with dynamic fields.

    Examples:
        Markdown component:

        ```python
        canvas_markdown = CanvasFormat(
            component="MarkdownFormat",
            title="Canvas Markdown Example",
            description="Canvas component with markdown content",
            text="# Canvas Component\\n\\nThis is a **canvas** with *markdown* content.\\n\\n"
                 "- Flexible structure\\n- Dynamic fields\\n- Component-based rendering"
        )
        ```

        Image component:

        ```python
        from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name

        canvas_image = CanvasFormat(
            component=get_qualified_class_name(ImageFormat),
            title="Canvas Image Example",
            description="Canvas component with image content",
            src="https://rustic-ai.github.io/rustic-ui-components/images/dragonscale-logo.svg",
            alt="Dragonscale logo in canvas"
        )
        ```
    """

    component: str
    model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)


# --- Layout ---------------------------------------------------------------------------------------------------------

LAYOUT_MAX_PARTS = 12
"""Parts in one layout."""
LAYOUT_MAX_COLUMNS = 3
LAYOUT_MAX_DEPTH = 2
"""How many levels down a layout can be nested."""
LAYOUT_MAX_TOTAL_PARTS = 40
"""Parts in the whole message, nested layouts included."""

LAYOUT_FORMAT = "LayoutFormat"
LAYOUT_WIRE_FORMAT = "updateLayoutFormat"
"""The format to send a `LayoutFormat` or a `LayoutPartUpdate` under."""

# Formats a part may use, with the model that checks the part's data.
LAYOUT_PART_FORMATS: Dict[str, type[BaseModel]] = {
    "TextFormat": TextFormat,
    "MarkdownFormat": MarkdownFormat,
    "TableFormat": TableFormat,
    "VegaLiteFormat": VegaLiteFormat,
    "MermaidFormat": MermaidFormat,
    "CodeFormat": CodeFormat,
    "FormFormat": FormFormat,
    "QuestionFormat": QuestionFormat,
}
# Formats whose component adds appended data to what it shows.
LAYOUT_APPENDABLE_FORMATS = frozenset({"TextFormat", "MarkdownFormat", "TableFormat", "VegaLiteFormat"})
# Formats that take an answer. Their `id` is their identity, so they are not updated.
LAYOUT_ANSWERABLE_FORMATS = frozenset({"FormFormat", "QuestionFormat"})

_layout_config = ConfigDict(
    alias_generator=to_camel, serialize_by_alias=True, validate_by_name=True, validate_by_alias=True
)


def _layout_dump(model: BaseModel) -> Dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_unset=True)


def _content_dump(content: DataFormat) -> Dict[str, Any]:
    """A part's content as it would go out on its own: defaults stay, as a form's `type: object` must."""
    return content.model_dump(mode="json", by_alias=True, exclude_none=True)


def _check_layout_chart(data: Dict[str, Any]) -> None:
    spec = data.get("spec")
    spec_data = spec.get("data") if isinstance(spec, dict) else None
    if isinstance(spec_data, dict) and "url" in spec_data:
        raise ValueError("a chart part carries its data in spec.data.values; spec.data.url is not loaded in a layout")


class LayoutPart(BaseModel):
    """One component in a layout.

    Example:
        ```python
        part = LayoutPart.of("alarms", TableFormat(title="Alarms", data=[{"time": "10:09", "alarm": "Pressure"}]))
        ```
    """

    model_config = _layout_config

    id: str = Field(min_length=1)
    """Unique across the whole message, nested layouts included."""
    format: str
    """The name of a message format, such as `TableFormat`."""
    data: Dict[str, JsonValue]
    """What that format takes, without `updateId` or `updateType`."""
    label: Optional[str] = None
    """The tab's name or the section's heading. Required in `tabs` and `sections`."""
    open: Optional[bool] = None
    """Sections only: whether the section starts open."""

    @classmethod
    def of(cls, id: str, content: DataFormat, label: Optional[str] = None, open: Optional[bool] = None) -> "LayoutPart":
        """Builds a part from a format object."""
        return cls(id=id, format=type(content).__name__, data=_content_dump(content), label=label, open=open)

    @classmethod
    def layout(
        cls,
        id: str,
        arrangement: Literal["stack", "columns", "tabs", "sections"],
        parts: "list[Union[LayoutPart, KeptPart]]",
        label: Optional[str] = None,
        open: Optional[bool] = None,
        widths: Optional[list[int]] = None,
        title: Optional[str] = None,
    ) -> "LayoutPart":
        """Builds a nested layout as a part."""
        body = LayoutBody(arrangement=arrangement, parts=parts, widths=widths, title=title)
        return cls(id=id, format=LAYOUT_FORMAT, data=_layout_dump(body), label=label, open=open)

    @model_validator(mode="after")
    def _check_part(self) -> "LayoutPart":
        for key in ("updateId", "updateType", "update_id", "update_type"):
            if key in self.data:
                raise ValueError(f"a part's data has no {key}; the layout carries it")
        if self.format == LAYOUT_FORMAT:
            LayoutBody.model_validate(self.data)
        elif self.format in LAYOUT_PART_FORMATS:
            LAYOUT_PART_FORMATS[self.format].model_validate(self.data)
            if self.format == "VegaLiteFormat":
                _check_layout_chart(self.data)
        else:
            raise ValueError(f"{self.format} can't be a part of a layout")
        return self


class KeptPart(BaseModel):
    """In a replacement layout: keep the part with this id as it is now, with its data, updates and answer.

    Example:
        ```python
        kept = KeptPart(id="pressure")
        ```
    """

    model_config = ConfigDict(extra="forbid", **_layout_config)

    id: str = Field(min_length=1)
    label: Optional[str] = None
    open: Optional[bool] = None


class LayoutBody(BaseModel):
    """The arrangement and parts of a layout. A nested layout is this, with no ID of its own."""

    model_config = _layout_config

    title: Optional[str] = None
    description: Optional[str] = None
    arrangement: Literal["stack", "columns", "tabs", "sections"]
    widths: Optional[list[int]] = None
    """Columns only: one whole number from 1 to 3 per part. Left out, the columns are equal."""
    parts: list[Union[LayoutPart, KeptPart]] = Field(min_length=1, max_length=LAYOUT_MAX_PARTS)

    @model_validator(mode="after")
    def _check_body(self) -> "LayoutBody":
        count = len(self.parts)
        if self.arrangement == "columns" and not 2 <= count <= LAYOUT_MAX_COLUMNS:
            raise ValueError(f"columns takes 2 to {LAYOUT_MAX_COLUMNS} parts, got {count}")
        if self.widths is not None:
            if self.arrangement != "columns":
                raise ValueError("widths is for columns only")
            if len(self.widths) != count or any(not 1 <= width <= 3 for width in self.widths):
                raise ValueError("widths needs one whole number from 1 to 3 per part")
        if self.arrangement in ("tabs", "sections"):
            for part in self.parts:
                if isinstance(part, LayoutPart) and not part.label:
                    raise ValueError(f"part {part.id} needs a label in {self.arrangement}")
        return self


def _walk_layout(body: LayoutBody, depth: int = 0):
    for part in body.parts:
        yield part, depth
        if isinstance(part, LayoutPart) and part.format == LAYOUT_FORMAT:
            yield from _walk_layout(LayoutBody.model_validate(part.data), depth + 1)


class LayoutFormat(LayoutBody, DataFormat):
    """Format that arranges existing components in one message, as a stack, columns, tabs or sections.

    Rustic Studio groups a layout with its updates and answers by `update_id`, which the app chooses. Send it
    under the format `updateLayoutFormat`, from the first message:
    `ctx.send_dict(payload=layout.to_wire(), format=LAYOUT_WIRE_FORMAT)`.

    Sending a complete layout again with the same `update_id` and `update_type=UpdateType.REPLACE` replaces
    the one shown. In a replacement, a `KeptPart` keeps a part as it is.

    Example:
        ```python
        layout = LayoutFormat(
            update_id="pump-7-signals-s1",
            title="Pump 7",
            arrangement="columns",
            widths=[2, 1],
            parts=[
                LayoutPart.of("pressure", VegaLiteFormat(
                    title="Pressure, bar",
                    spec={"mark": "line", "data": {"values": []}}
                )),
                LayoutPart.of("alarms", TableFormat(title="Alarms", data=[])),
            ],
        )
        ```
    """

    # The layout's ID. Required, and chosen by the app.
    update_id: str = Field(min_length=1)  # type: ignore[assignment]

    @model_validator(mode="after")
    def _check_layout(self) -> "LayoutFormat":
        if self.update_type == UpdateType.APPEND:
            raise ValueError("a complete layout replaces the one shown; to add to one part, send a LayoutPartUpdate")
        seen: set[str] = set()
        for part, depth in _walk_layout(self):
            if part.id in seen:
                raise ValueError(f"part id {part.id} is used twice")
            seen.add(part.id)
            if depth > LAYOUT_MAX_DEPTH:
                raise ValueError(f"a layout can be nested {LAYOUT_MAX_DEPTH} levels down, no deeper")
            if len(seen) > LAYOUT_MAX_TOTAL_PARTS:
                raise ValueError(f"a message holds at most {LAYOUT_MAX_TOTAL_PARTS} parts in all")
            if isinstance(part, KeptPart) and self.update_type is None:
                raise ValueError(f"part {part.id} has no format: only a replacement layout can keep a part")
        return self

    def to_wire(self) -> Dict[str, Any]:
        """The dictionary to send, with the names Studio reads and unset fields left out."""
        return _layout_dump(self)


class LayoutPartUpdate(BaseModel):
    """New data for one part of a layout. Send it under the format `updateLayoutFormat`.

    Example:
        ```python
        update = LayoutPartUpdate.of(
            "pump-7-signals-s1",
            "alarms",
            TableFormat(data=[{"time": "10:09", "alarm": "Pressure above 4 bar"}]),
            UpdateType.APPEND,
        )
        ```
    """

    model_config = _layout_config

    update_id: str = Field(min_length=1)
    """The layout's `update_id`."""
    part_id: str = Field(min_length=1)
    update_type: UpdateType
    data: Dict[str, JsonValue]

    @classmethod
    def of(cls, update_id: str, part_id: str, content: DataFormat, update_type: UpdateType) -> "LayoutPartUpdate":
        """Builds an update from a format object, and refuses one Studio would not apply."""
        name = type(content).__name__
        if name not in LAYOUT_PART_FORMATS:
            raise ValueError(f"{name} can't be a part of a layout")
        if name in LAYOUT_ANSWERABLE_FORMATS:
            raise ValueError(
                f"{name} takes an answer, so it isn't updated: replace the layout with a part that has a new id"
            )
        if update_type == UpdateType.APPEND and name not in LAYOUT_APPENDABLE_FORMATS:
            raise ValueError(f"{name} can be replaced but not appended to")
        data = _content_dump(content)
        if name == "VegaLiteFormat":
            _check_layout_chart(data)
            if update_type == UpdateType.REPLACE and set(data.get("spec", {})) <= {"data"}:
                # Studio makes the replacement the chart's whole definition once an append follows it.
                raise ValueError("a chart replace carries the whole spec, not only its data")
        return cls(update_id=update_id, part_id=part_id, update_type=update_type, data=data)

    def to_wire(self) -> Dict[str, Any]:
        """The dictionary to send, with the names Studio reads."""
        return _layout_dump(self)
