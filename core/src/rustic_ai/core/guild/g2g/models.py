"""
Message types for guild-to-guild communication.

A format names its class's module, and blueprints route on it, so these types are kept in a module of
their own rather than beside the agents that send them.
"""

from pydantic import BaseModel, Field

from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name


class RemoteRequestFailed(BaseModel):
    """
    The answer to a forwarded request that the target guild will not give.

    The asking guild's GatewayAgent sends it into its own guild as if it had come back from the target:
    in reply to the original request, on its thread, with the request's session state restored and the
    origin guild stack an answer would have had. It is sent when the runtime answers for a target that is
    down, or when the request's reply deadline passes. A GatewayAgent never forwards one to another guild.

    Attributes:
        reason: ``target_down`` when the runtime answered for a target that isn't running, ``deadline``
            when no answer came within the envoy's reply_deadline_seconds. Consumers must accept other
            values.
        target_guild: The guild the request was sent to.
        request_format: The format of the request.
        detail: Why, in a few words.
    """

    reason: str = Field(description="target_down or deadline; consumers must accept other values.")
    target_guild: str
    request_format: str
    detail: str = ""


REMOTE_REQUEST_FAILED_FORMAT = get_qualified_class_name(RemoteRequestFailed)
