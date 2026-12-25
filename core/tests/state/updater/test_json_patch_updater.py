import jsonpatch
import pytest

from rustic_ai.core.messaging import JsonDict
from rustic_ai.core.state.manager.diskcache_state_manager import DiskCacheStateManager
from rustic_ai.core.state.manager.in_memory_state_manager import InMemoryStateManager
from rustic_ai.core.state.models import (
    StateFetchRequest,
    StateOwner,
    StateUpdateFormat,
    StateUpdateRequest,
)
from rustic_ai.core.state.updater.json_patch_updater import JsonPatchUpdater


class TestJsonPatchUpdater:
    @pytest.fixture
    def state(self) -> JsonDict:
        return {"name": "John", "age": 30, "city": "New York"}

    @pytest.fixture
    def update(self) -> JsonDict:
        return {
            "operations": [
                {"op": "replace", "path": "/age", "value": 31},
                {"op": "add", "path": "/married", "value": True},
            ]
        }

    @pytest.fixture
    def updated_state(self) -> JsonDict:
        return {"name": "John", "age": 31, "city": "New York", "married": True}

    def test_apply_update(self, state: JsonDict, update: JsonDict, updated_state: JsonDict):
        assert JsonPatchUpdater.apply_update(state, update) == updated_state

    # jlx1999s reported the lost null values and "from" pointers in rustic-ai/rustic-ai#503,
    # and proposed a fix in rustic-ai/rustic-ai#504.
    @pytest.mark.parametrize(
        "operations, expected",
        [
            ([{"op": "add", "path": "/a", "value": None}], {"a": None, "n": None}),
            ([{"op": "replace", "path": "/a", "value": None}], {"a": None, "n": None}),
            ([{"op": "test", "path": "/n", "value": None}], {"a": {"b": 1}, "n": None}),
            ([{"op": "copy", "from": "/a", "path": "/c"}], {"a": {"b": 1}, "c": {"b": 1}, "n": None}),
            ([{"op": "move", "from": "/a", "path": "/c"}], {"c": {"b": 1}, "n": None}),
            ([{"op": "remove", "path": "/a"}], {"n": None}),
            ([{"op": "add", "path": "/a", "value": 0}], {"a": 0, "n": None}),
            ([{"op": "add", "path": "/a", "value": ""}], {"a": "", "n": None}),
        ],
    )
    def test_nulls_and_source_paths_are_kept(self, operations: list, expected: JsonDict):
        assert JsonPatchUpdater.apply_update({"a": {"b": 1}, "n": None}, {"operations": operations}) == expected

    @pytest.mark.parametrize("op", ["add", "replace", "test"])
    def test_a_missing_value_is_not_a_null(self, state: JsonDict, op: str):
        with pytest.raises(jsonpatch.InvalidJsonPatch):
            JsonPatchUpdater.apply_update(state, {"operations": [{"op": op, "path": "/age"}]})

    @pytest.mark.parametrize("on_disk", [False, True])
    def test_state_managers_keep_nulls_and_source_paths(self, on_disk: bool, tmp_path):
        manager = DiskCacheStateManager(cache_dir=str(tmp_path)) if on_disk else InMemoryStateManager()
        operations = [
            {"op": "add", "path": "/a", "value": {"b": 1}},
            {"op": "copy", "from": "/a", "path": "/c"},
            {"op": "move", "from": "/a", "path": "/d"},
            {"op": "add", "path": "/n", "value": None},
        ]
        manager.update_state(
            StateUpdateRequest(
                state_owner=StateOwner.GUILD,
                guild_id="g",
                update_format=StateUpdateFormat.JSON_PATCH,
                state_update={"operations": operations},
            )
        )
        stored = manager.get_state(StateFetchRequest(state_owner=StateOwner.GUILD, guild_id="g"))
        assert stored.state == {"c": {"b": 1}, "d": {"b": 1}, "n": None}
