from pathlib import Path

import jsonpatch
import pytest

from rustic_ai.core.state.manager.diskcache_state_manager import DiskCacheStateManager
from rustic_ai.core.state.manager.in_memory_state_manager import InMemoryStateManager
from rustic_ai.core.state.models import (
    StateFetchRequest,
    StateOwner,
    StateUpdateFormat,
    StateUpdateRequest,
)
from rustic_ai.core.state.updater.json_patch_updater import JsonPatchUpdater
from rustic_ai.core.utils.json_utils import JsonDict


@pytest.mark.parametrize("operation", ["add", "replace", "test"])
def test_explicit_null_is_a_json_patch_value(operation: str):
    state: JsonDict = {"nullable": None}
    update: JsonDict = {"operations": [{"op": operation, "path": "/nullable", "value": None}]}

    assert JsonPatchUpdater.apply_update(state, update) == {"nullable": None}
    assert state == {"nullable": None}


@pytest.mark.parametrize("operation", ["copy", "move"])
def test_source_pointer_is_preserved(operation: str):
    state: JsonDict = {"source": {"items": [1, None]}}
    update: JsonDict = {"operations": [{"op": operation, "from": "/source", "path": "/destination"}]}

    expected: JsonDict = {"destination": {"items": [1, None]}}
    if operation == "copy":
        expected["source"] = {"items": [1, None]}
    assert JsonPatchUpdater.apply_update(state, update) == expected
    assert state == {"source": {"items": [1, None]}}


@pytest.mark.parametrize("value", [False, 0, "", [], {}])
def test_other_falsey_values_are_preserved(value):
    assert JsonPatchUpdater.apply_update({}, {"operations": [{"op": "add", "path": "/value", "value": value}]}) == {
        "value": value
    }


@pytest.mark.parametrize("operation", ["add", "replace"])
def test_missing_value_does_not_become_explicit_null(operation: str):
    with pytest.raises(jsonpatch.InvalidJsonPatch):
        JsonPatchUpdater.apply_update({"value": 1}, {"operations": [{"op": operation, "path": "/value"}]})


def test_remove_does_not_require_value_or_source():
    assert JsonPatchUpdater.apply_update({"value": 1}, {"operations": [{"op": "remove", "path": "/value"}]}) == {}


@pytest.mark.parametrize("backend", ["memory", "disk"])
def test_state_update_round_trip_with_patch_operands(backend: str, tmp_path: Path):
    manager = InMemoryStateManager() if backend == "memory" else DiskCacheStateManager(cache_dir=str(tmp_path))
    try:
        manager.update_state(
            StateUpdateRequest(
                state_owner=StateOwner.GUILD, guild_id="guild", state_update={"source": [1, None], "nullable": "before"}
            )
        )
        update = manager.update_state(
            StateUpdateRequest(
                state_owner=StateOwner.GUILD,
                guild_id="guild",
                update_format=StateUpdateFormat.JSON_PATCH,
                state_update={
                    "operations": [
                        {"op": "replace", "path": "/nullable", "value": None},
                        {"op": "copy", "from": "/source", "path": "/destination"},
                        {"op": "test", "path": "/nullable", "value": None},
                    ]
                },
            )
        )
        fetched = manager.get_state(StateFetchRequest(state_owner=StateOwner.GUILD, guild_id="guild"))
        assert update.state == fetched.state == {"source": [1, None], "nullable": None, "destination": [1, None]}
        assert update.version == fetched.version == 2
    finally:
        if isinstance(manager, DiskCacheStateManager):
            manager._cache.close()
