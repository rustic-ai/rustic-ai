import re
from typing import Optional, Union

from litellm.utils import ModelResponse as LitellmModelResponse
from pydantic import BaseModel

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionResponse,
    CompletionUsage,
)
from rustic_ai.core.utils.basic_class_utils import get_class_from_name
from rustic_ai.core.utils.json_utils import JsonDict


class ResponseUtils:
    @staticmethod
    def from_litellm(litellm_response: LitellmModelResponse) -> ChatCompletionResponse:
        response_dict = litellm_response.model_dump()
        response = ChatCompletionResponse.model_validate(response_dict)

        if response.usage is None:
            response.usage = CompletionUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)

        return response


_PASSTHROUGH_FORMAT_TYPES = ("json_object", "text")


def _is_complete_response_format(value: dict) -> bool:
    """Whether ``value`` is already a provider response format rather than a bare JSON schema."""
    format_type = value.get("type")
    if format_type == "json_schema":
        return isinstance(value.get("json_schema"), dict)
    return format_type in _PASSTHROUGH_FORMAT_TYPES


def _schema_name(text: str) -> str:
    """A json_schema name: letters, digits, underscores and dashes, at most 64 characters."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:64] or "response"


def transform_response_format(value: Optional[Union[dict, str]]):
    """Turn a request's ``response_format`` into the provider form.

    Accepts a bare JSON schema (wrapped as a strict ``json_schema`` format), the qualified name of a
    pydantic model (its JSON schema, wrapped the same way), or an already complete response format
    (``{"type": "json_schema", "json_schema": {...}}``, ``{"type": "json_object"}`` or
    ``{"type": "text"}``), which is returned unchanged.
    """
    if value is None:
        return None
    if isinstance(value, dict) and _is_complete_response_format(value):
        return value
    # OpenAI requires a name for a json_schema format; other providers ignore it.
    result: JsonDict = {
        "type": "json_schema",
        "json_schema": {"name": "response", "schema": {}, "strict": True},
    }
    if isinstance(value, dict):
        title = value.get("title")
        if isinstance(title, str) and title:
            result["json_schema"]["name"] = _schema_name(title)
        result["json_schema"]["schema"] = value
        return result
    if isinstance(value, str):
        format_type = get_class_from_name(value)
        # If it's a Pydantic model class, convert to JSON schema
        if isinstance(format_type, type) and issubclass(format_type, BaseModel):
            result["json_schema"]["name"] = _schema_name(format_type.__name__)
            result["json_schema"]["schema"] = format_type.model_json_schema()
            return result
    return None
