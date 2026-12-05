"""The platform's retry and stop endpoints: users act on a guild through the API, never by messaging its manager."""

import json
import time
from typing import Callable

from sqlmodel import Session

from rustic_ai.api_server.guilds.schema import LaunchGuildReq
from rustic_ai.core.agents.system.launch import AgentLaunchFailure, LaunchFailureReason
from rustic_ai.core.agents.testutils import EchoAgent
from rustic_ai.core.guild import Agent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import BaseAgentProps, GuildSpec
from rustic_ai.core.guild.metastore import AgentModel, GuildModel, Metastore
from rustic_ai.core.guild.metastore.models import AgentStatus, GuildStatus


class ExplodingAgent(Agent[BaseAgentProps]):
    def __init__(self):
        raise RuntimeError("boom")


def _wait_for(predicate: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _spec(*agents) -> GuildSpec:
    return GuildSpec(
        name="RetryGuild",
        description="Guild for retry and stop",
        properties={"storage": {"class": "rustic_ai.core.messaging.storage.InMemoryStorage", "properties": {}}},
        agents=list(agents),
    )


def _create(client, org_id, spec: GuildSpec) -> str:
    data = json.loads(LaunchGuildReq(spec=spec, org_id=org_id).model_dump_json())
    response = client.post("/api/guilds", json=data)
    assert response.status_code == 201
    return response.json()["id"]


def _agent_row(guild_id: str, agent_id: str) -> AgentModel:
    with Session(Metastore.get_engine()) as session:
        row = AgentModel.get_by_id(session, guild_id, agent_id)
        assert row is not None
        session.expunge(row)
        return row


def _guild_row(guild_id: str) -> GuildModel:
    with Session(Metastore.get_engine()) as session:
        row = GuildModel.get_by_id(session, guild_id)
        assert row is not None
        session.expunge(row)
        return row


def _agent(cls, agent_id: str):
    return AgentBuilder(cls).set_id(agent_id).set_name(agent_id).set_description(agent_id).build_spec()


def test_stop_through_the_running_manager(client, org_id):
    guild_id = _create(client, org_id, _spec(_agent(EchoAgent, "echo")))
    assert _wait_for(lambda: _agent_row(guild_id, "echo").status == AgentStatus.RUNNING)

    response = client.post(f"/api/guilds/{guild_id}/stop", json={"user_id": "u1"})
    assert response.status_code == 202 and response.json() == {"mode": "requested"}
    assert _wait_for(lambda: _guild_row(guild_id).status == GuildStatus.STOPPED)


def test_stop_without_a_manager(client, org_id):
    spec = _spec(_agent(EchoAgent, "echo"))
    spec.id = "unlaunched-guild"
    with Session(Metastore.get_engine()) as session:
        session.add(GuildModel.from_guild_spec(spec, org_id))
        session.commit()

    response = client.post(f"/api/guilds/{spec.id}/stop", json={"user_id": "u1"})
    assert response.status_code == 202 and response.json() == {"mode": "stopped"}
    assert _guild_row(spec.id).status == GuildStatus.STOPPED


def test_retry_through_the_running_manager(client, org_id):
    guild_id = _create(client, org_id, _spec(_agent(ExplodingAgent, "boom")))
    assert _wait_for(lambda: _agent_row(guild_id, "boom").last_error is not None)
    first = AgentLaunchFailure.model_validate(_agent_row(guild_id, "boom").last_error)
    assert first.reason == LaunchFailureReason.AGENT_INIT_FAILED

    details = client.get(f"/api/guilds/{guild_id}").json()
    assert details["status"] == GuildStatus.ERROR

    response = client.post(f"/api/guilds/{guild_id}/retry", json={"requested_by": "u1"})
    assert response.status_code == 202 and response.json() == {"mode": "requested"}

    def failed_again_under_a_new_launch():
        row = _agent_row(guild_id, "boom")
        return row.last_error is not None and row.last_error["launch_id"] != first.launch_id

    assert _wait_for(failed_again_under_a_new_launch)


def test_retry_without_a_manager_clears_failures_and_relaunches(client, org_id, monkeypatch):
    spec = _spec(_agent(EchoAgent, "echo"))
    spec.id = "crashed-guild"
    builder = GuildBuilder.from_spec(spec)
    full_spec = builder.build_spec()
    failure = AgentLaunchFailure(
        launch_id="L1", reason=LaunchFailureReason.CREDENTIAL_MISSING, terminal=True
    ).model_dump(mode="json")
    with Session(Metastore.get_engine()) as session:
        guild_model = GuildModel.from_guild_spec(full_spec, org_id)
        guild_model.status = GuildStatus.ERROR
        guild_model.last_error = failure
        session.add(guild_model)
        row = AgentModel.from_agent_spec(full_spec.id, full_spec.agents[0], position=0)
        row.status = AgentStatus.ERROR
        row.last_error = failure
        session.add(row)
        session.commit()

    response = client.post(f"/api/guilds/{spec.id}/retry", json={"requested_by": "u1"})
    assert response.status_code == 202 and response.json() == {"mode": "relaunched"}
    assert _guild_row(spec.id).last_error is None
    assert _wait_for(lambda: _agent_row(spec.id, "echo").status == AgentStatus.RUNNING)
    assert _agent_row(spec.id, "echo").last_error is None


def test_retry_unknown_guild(client):
    response = client.post("/api/guilds/nope/retry", json={"requested_by": "u1"})
    assert response.status_code == 404


def test_retry_without_a_manager_leaves_other_users_proxies_alone(client, org_id):
    spec = _spec(_agent(EchoAgent, "echo"))
    spec.id = "shared-guild"
    full_spec = GuildBuilder.from_spec(spec).build_spec()
    failure = AgentLaunchFailure(
        launch_id="L1", reason=LaunchFailureReason.CREDENTIAL_MISSING, terminal=True
    ).model_dump(mode="json")
    with Session(Metastore.get_engine()) as session:
        guild_model = GuildModel.from_guild_spec(full_spec, org_id)
        guild_model.status = GuildStatus.ERROR
        session.add(guild_model)
        for position, agent_id in enumerate(["upa-u1", "upa-u2"]):
            row = AgentModel.from_agent_spec(full_spec.id, _agent(EchoAgent, agent_id), position=position + 1)
            row.status = AgentStatus.ERROR
            row.last_error = failure
            session.add(row)
        session.commit()

    # An empty list means every agent, as when the field is left out.
    response = client.post(f"/api/guilds/{spec.id}/retry", json={"requested_by": "u1", "agent_ids": []})
    assert response.status_code == 202 and response.json() == {"mode": "relaunched"}
    assert _agent_row(spec.id, "upa-u1").last_error is None
    assert _agent_row(spec.id, "upa-u2").last_error == failure
