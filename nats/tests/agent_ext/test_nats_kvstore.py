"""Tests for NATSKVStore."""

import os

import pytest

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencySpec
from rustic_ai.nats.agent_ext.kvstore import NATSKVStoreResolver

from rustic_ai.testing.agent_ext.base_test_kvstore import BaseTestKVStore


class TestNATSKVStore(BaseTestKVStore):
    @pytest.fixture
    def dep_map(self) -> dict:
        nats_url = os.environ.get("NATS_URL", "nats://localhost:4222")
        return {
            "kvstore": DependencySpec(
                class_name=NATSKVStoreResolver.get_qualified_class_name(),
                properties={"servers": [nats_url]},
            )
        }


class TestNATSKVStoreFromNatsUrl(BaseTestKVStore):
    """With no servers, the resolver connects to the server NATS_URL names."""

    @pytest.fixture
    def dep_map(self, monkeypatch) -> dict:
        monkeypatch.setenv("NATS_URL", os.environ.get("NATS_URL", "nats://localhost:4222"))
        return {
            "kvstore": DependencySpec(
                class_name=NATSKVStoreResolver.get_qualified_class_name(),
                properties={},
            )
        }


def test_servers_come_from_nats_url_only_when_unset(monkeypatch):
    from rustic_ai.nats.agent_ext import kvstore

    seen = []

    class Manager:
        def __init__(self, config):
            seen.append(config.servers)

        def get_js(self):
            return None

        def run_async(self, coro):
            coro.close()
            return None

    monkeypatch.setattr(kvstore, "NATSConnectionManager", Manager)
    monkeypatch.setenv("NATS_URL", "nats://a:1, nats://b:2")

    NATSKVStoreResolver()
    NATSKVStoreResolver(servers=[])
    NATSKVStoreResolver(servers=None)
    NATSKVStoreResolver(servers=["nats://given:3"])
    monkeypatch.delenv("NATS_URL")
    NATSKVStoreResolver()

    assert seen == [
        ["nats://a:1", "nats://b:2"],
        ["nats://a:1", "nats://b:2"],
        ["nats://a:1", "nats://b:2"],
        ["nats://given:3"],
        ["nats://localhost:4222"],
    ]
