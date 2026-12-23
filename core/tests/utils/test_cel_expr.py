import json

import celpy
import pytest

from rustic_ai.core.messaging.core.message import Priority
from rustic_ai.core.utils.cel_expr import CelExpressionEvaluator


class TestCelExpressionEvaluator:
    def setup_method(self):
        self.evaluator = CelExpressionEvaluator()

    def test_simple_expression(self):
        expr = "payload.numkey > 10"
        result = self.evaluator.eval(expr, {"payload": {"numkey": 15}})
        assert result is True, "Expression should evaluate to True"

    def test_simple_false_expression(self):
        expr = "payload.numkey > 10"
        result = self.evaluator.eval(expr, {"payload": {"numkey": 5}})
        assert result is False, "Expression should evaluate to False"

    def test_string_comparison(self):
        expr = "payload.name == 'Alice'"
        result = self.evaluator.eval(expr, {"payload": {"name": "Alice"}})
        assert result is True

    def test_arithmetic_expression(self):
        expr = "payload.x * payload.y + 10"
        result = self.evaluator.eval(expr, {"payload": {"x": 2, "y": 5}})
        assert result == 20

    def test_array_access(self):
        expr = "payload.values[1]"
        result = self.evaluator.eval(expr, {"payload": {"values": [10, 20, 30]}})
        assert result == 20

    def test_object_field_access(self):
        expr = "payload.user.name"
        result = self.evaluator.eval(expr, {"payload": {"user": {"name": "Bob"}}})
        assert result == "Bob"

    def test_conditional_expression(self):
        expr = "payload.age > 18 ? 'adult' : 'minor'"
        result = self.evaluator.eval(expr, {"payload": {"age": 20}})
        assert result == "adult"

    def test_nested_objects_and_arrays(self):
        expr = "payload.users[0].details.city"
        result = self.evaluator.eval(
            expr,
            {
                "payload": {
                    "users": [
                        {"details": {"city": "Wonderland"}},
                        {"details": {"city": "Elsewhere"}},
                    ]
                }
            },
        )
        assert result == "Wonderland"

    def test_boolean_logic(self):
        expr = "payload.isActive && !payload.isBanned"
        result = self.evaluator.eval(expr, {"payload": {"isActive": True, "isBanned": False}})
        assert result is True

    def test_math_operations(self):
        expr = "(payload.a + payload.b) * payload.c"
        result = self.evaluator.eval(expr, {"payload": {"a": 2.0, "b": 3.0, "c": 4.0}})
        assert result == 20.0

    def test_null_check(self):
        expr = "payload.value == null"
        result = self.evaluator.eval(expr, {"payload": {"value": None}})
        assert result is True

    def test_custom_function_uppercase(self):
        def caps(x):
            return x.upper()

        self.evaluator.add_function("caps", caps)
        expr = "caps(payload.name)"
        result = self.evaluator.eval(expr, {"payload": {"name": "rustic"}})
        assert result == "RUSTIC"

    def test_multiple_custom_functions(self):
        def add(a, b):
            return a + b

        def square(x):
            return x * x

        self.evaluator.add_function("add", add)
        self.evaluator.add_function("square", square)

        expr = "square(add(payload.a, payload.b))"
        result = self.evaluator.eval(expr, {"payload": {"a": 2, "b": 3}})
        assert result == 25

    def test_expression_with_error(self):
        expr = "payload.nonexistent.field"
        with pytest.raises(Exception):
            self.evaluator.eval(expr, {"payload": {"exists": "yes"}})

    def test_expression_with_complex_data(self):
        expr = "payload.orders[0].items[1].quantity"
        result = self.evaluator.eval(
            expr,
            {"payload": {"orders": [{"items": [{"id": "item-1", "quantity": 2}, {"id": "item-2", "quantity": 5}]}]}},
        )
        assert result == 5

    @pytest.mark.parametrize("number", [2**63 - 1, 2**63, 2**64 - 1, -(2**63), Priority.LOW])
    def test_a_64_bit_integer_is_kept(self, number):
        """Message ids are unsigned 64-bit, and a priority is an enum."""
        assert self.evaluator.eval("m.id", {"m": {"id": number}}) == number

    @pytest.mark.parametrize(
        "expression",
        [
            "m.normal == m.thread[0]",
            "m.normal != m.urgent",
            "m.urgent < m.normal",
            "m.normal != 5",
            "m.normal in m.thread",
        ],
    )
    def test_message_ids_compare_whatever_their_priority(self, expression):
        """The priority is in the id's top bits, so only some ids fit CEL's signed integer."""
        ids = {"m": {"urgent": 2**62, "normal": 2**63 + 1, "thread": [2**63 + 1, 2**62]}}
        assert self.evaluator.eval(expression, ids) is True

    @pytest.mark.parametrize(
        "expression",
        [
            "n > 2.5",
            "n * 1.5 == 6.0",
            "n < price",
            "whole != 10",
            "n != null",
            "n != 'x'",
            "big != 5",
            "ok ? true : n > 9",
        ],
    )
    def test_a_variable_mixes_with_other_types(self, expression):
        variables = {"n": 4, "price": 10.5, "whole": 10.5, "big": 2**63 + 1, "ok": True}
        assert self.evaluator.eval(expression, variables) is True

    @pytest.mark.parametrize("expression", ['{"r": m.missing}', '{"r": [1, m.missing]}', '{"r": {"s": m.n > "x"}}'])
    def test_a_failure_inside_the_result_is_raised(self, expression):
        with pytest.raises(celpy.CELEvalError):
            self.evaluator.eval(expression, {"m": {"n": 1}})

    def test_a_dotted_variable(self):
        assert self.evaluator.eval("a.b", {"a.b": 4}) == 4

    def test_a_custom_functions_boolean_stays_one(self):
        self.evaluator.add_function("yes", lambda: True)
        assert self.evaluator.eval('{"r": yes()}') == {"r": True}
        assert self.evaluator.eval('{"r": yes()}')["r"] is True

    def test_the_result_is_plain_python(self):
        result = self.evaluator.eval('{"yes": a, "list": [false, 1, 2.5, null, "x"]}', {"a": True})
        assert json.dumps(result) == '{"yes": true, "list": [false, 1, 2.5, null, "x"]}'
        assert type(result) is dict and type(result["list"]) is list

    @pytest.mark.parametrize("written", ["2026-01-01T00:00:00Z", "60s"])
    def test_a_time_becomes_text(self, written):
        kind = "duration" if written == "60s" else "timestamp"
        assert self.evaluator.eval(f'{{"at": {kind}("{written}")}}') == {"at": written}

    def test_a_variable_that_is_not_an_identifier_is_ignored(self):
        assert self.evaluator.eval("a", {"a": 1, "my-key": 2}) == 1
