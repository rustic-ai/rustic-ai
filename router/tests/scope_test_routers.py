"""Scripted routers for the tests."""

import threading
import time

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.router import RouteInput, Router, RouterResult

CALLS: list[RouteInput] = []
_lock = threading.Lock()


class ScriptedRouter(Router):
    def __init__(self, route: str, confidence: float, delay: float = 0.0, fail: bool = False):
        self._route, self._confidence, self._delay, self._fail = route, confidence, delay, fail

    def route(self, request: RouteInput) -> RouterResult:
        with _lock:
            CALLS.append(request)
        if self._delay:
            time.sleep(self._delay)
        if self._fail:
            raise RuntimeError("the model is down")
        return RouterResult(route=self._route, confidence=self._confidence, reason="scripted")


class ScriptedRouterResolver(DependencyResolver[Router]):
    memoize_resolution = False

    def __init__(self, route: str = "", confidence: float = 1.0, delay: float = 0.0, fail: bool = False):
        super().__init__()
        self._router = ScriptedRouter(route, confidence, delay, fail)

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> Router:
        return self._router


class BrokenResolver(DependencyResolver[Router]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> Router:
        raise ValueError("no model configured")


class NotARouterResolver(DependencyResolver[object]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> object:
        return object()


class SlowResolver(DependencyResolver[Router]):
    """Takes longer to resolve than the tests' timeout."""

    memoize_resolution = False

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> Router:
        time.sleep(2.0)
        return ScriptedRouter("handle", 1.0)
