import re
from typing import Any, Callable, Dict, Optional

import celpy
from celpy import celtypes

# celpy reads a dotted name as a path, so a key such as "a.b" can be used too.
_NAME = re.compile(r"[_a-zA-Z]\w*(\.[_a-zA-Z]\w*)*", re.ASCII)


def _to_cel(value: Any) -> Any:
    """A JSON value as CEL types, except an integer too big for CEL's signed one.

    Message ids are unsigned 64-bit. Left as a Python integer, one compares with any other number; CEL's own unsigned
    type refuses to be compared with a signed one.
    """
    if isinstance(value, dict):
        return celtypes.MapType({_to_cel(key): _to_cel(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return celtypes.ListType([_to_cel(item) for item in value])
    if isinstance(value, int) and not -(2**63) <= value < 2**63:
        return int(value)
    return celpy.json_to_cel(value)


def _to_python(value: Any) -> Any:
    """A CEL result as plain Python values. CEL's own booleans are integers, and would be written to JSON as 1 and 0.

    Raises:
        CELEvalError: If a part of the result failed. CEL leaves the error in the object or list it makes.
    """
    if isinstance(value, celpy.CELEvalError):
        raise value
    if isinstance(value, (bool, celtypes.BoolType)):
        return bool(value)
    if isinstance(value, dict):
        return {_to_python(key): _to_python(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_python(item) for item in value]
    if isinstance(value, (celtypes.TimestampType, celtypes.DurationType)):
        return str(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, bytes):
        return bytes(value)
    return value


class CelExpressionEvaluator:
    """
    Unified CEL expression evaluator for Rustic AI.
    Wraps cel-python to provide an easy API for evaluating expressions with context.
    """

    def __init__(self):
        self.celpy_env = celpy.Environment()
        self._custom_funcs: Dict[str, Callable] = {}

    def add_function(self, name: str, func: Callable):
        """
        Add a custom function to the CEL environment.
        """
        self._custom_funcs[name] = func

    def _build_context(self, variables: Dict[str, Any]) -> Dict[str, Any]:
        """
        Convert plain Python values into CEL types for evaluation.

        A number, text or null stays a Python value, which CEL compares with any type: as a CEL value, an integer
        can't be compared with 2.5 or null.

        A name that no expression can use as a variable, such as ``my-key``, is left out: CEL refuses the whole
        context because of it.
        """
        return {
            name: _to_cel(value) if isinstance(value, (dict, list, tuple, bool)) else value
            for name, value in variables.items()
            if _NAME.fullmatch(name)
        }

    def compile(self, expression: str):
        """
        Compile CEL expression into a reusable program.
        Uses caching for performance.
        """
        ast = self.celpy_env.compile(expression)
        prgm = self.celpy_env.program(ast, functions=self._custom_funcs)

        return prgm

    def eval(self, expression: str, variables: Optional[Dict[str, Any]] = None) -> Any:
        """
        Evaluate a CEL expression with optional variables. The result is made of plain Python values.
        """
        prgm = self.compile(expression)
        return _to_python(prgm.evaluate(self._build_context(variables or {})))
