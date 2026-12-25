from typing import List, Optional

import jsonpatch
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from rustic_ai.core.state.updater.state_updater import StateUpdater
from rustic_ai.core.utils import JsonDict


class JsonPatchOperation(BaseModel):
    """
    A class to represent a JSON patch operation.
    """

    model_config = ConfigDict(populate_by_name=True)

    op: str
    path: str
    value: Optional[JsonValue] = None
    from_path: Optional[str] = Field(default=None, alias="from", description="Where move and copy read from.")


class JsonPatchUpdate(BaseModel):
    """
    A class to represent a JSON patch update.
    """

    operations: List[JsonPatchOperation] = Field(
        description="The operations to apply to the state.",
    )

    def get_ops(self) -> list:
        # Only what was given: a null value is a value.
        return [op.model_dump(exclude_unset=True, by_alias=True) for op in self.operations]


class JsonPatchUpdater(StateUpdater):
    """
    A class to apply a JSON patch to the state.
    """

    @staticmethod
    def apply_update(state: JsonDict, update: JsonDict) -> JsonDict:
        parsed_update = JsonPatchUpdate.model_validate(update)
        return jsonpatch.apply_patch(state, parsed_update.get_ops())
