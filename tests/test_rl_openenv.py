import inspect
from dataclasses import asdict

import pytest

from tracemedic.rl_incidents.environment import TOOL_SCHEMAS, IncidentEnv, oracle_actions
from tracemedic.rl_incidents.scenarios import generate
from tracemedic.rl_incidents.trl_factory import IncidentToolFactory


def test_trl_factory_replays_the_same_environment_and_hides_reward_from_tools():
    scenario = generate("train", 1, stress="contradictory")[0]
    reference = IncidentEnv(scenario)
    factory = IncidentToolFactory()
    assert factory.reset(scenario=asdict(scenario), prompt=[]).strip() == reference.prompt
    tool_names = {
        name
        for name, _ in inspect.getmembers(type(factory), predicate=inspect.isfunction)
        if name not in ("reset", "get_reward") and not name.startswith("_")
    }
    assert tool_names == {schema["function"]["name"] for schema in TOOL_SCHEMAS}
    for action in oracle_actions(scenario):
        returned = getattr(factory, action.name)(**action.arguments)
        expected = reference.step(action.name, action.arguments)
        assert returned == reference.observation(expected)
    assert factory.get_reward() == reference.score()["success"] == 1


def test_openenv_typed_action_replays_a_complete_trajectory():
    pytest.importorskip("openenv")
    from tracemedic.rl_incidents.openenv_adapter import IncidentAction, OpenEnvIncident

    scenario = generate("train", 1, stress="contradictory")[0]
    reference = IncidentEnv(scenario)
    environment = OpenEnvIncident()
    first = environment.reset(scenario=asdict(scenario))
    assert first.text == reference.prompt
    assert not first.done
    for index, action in enumerate(oracle_actions(scenario), 1):
        result = environment.step(IncidentAction(name=action.name, arguments=action.arguments))
        assert result.result == reference.step(action.name, action.arguments)
        assert result.text == reference.observation(result.result)
        assert result.done == reference.done
        assert environment.state.step_count == index
    assert result.reward == float(reference.score()["success"]) == 1
    assert environment.step(IncidentAction(name="verify")).reward == 0


def test_openenv_websocket_sessions_have_independent_state():
    pytest.importorskip("openenv")
    from fastapi.testclient import TestClient

    from tracemedic.rl_incidents.openenv_adapter import create_incident_app

    scenario = generate("train", 1, stress="missing")[0]
    with TestClient(create_incident_app()) as client:
        with client.websocket_connect("/ws") as one, client.websocket_connect("/ws") as two:
            for session, episode_id in ((one, "first"), (two, "second")):
                session.send_json(
                    {
                        "type": "reset",
                        "data": {"episode_id": episode_id, "scenario": asdict(scenario)},
                    }
                )
                initial = session.receive_json()
                assert initial["type"] == "observation"
                assert initial["data"]["done"] is False
            for action in oracle_actions(scenario):
                one.send_json(
                    {
                        "type": "step",
                        "data": {
                            "name": action.name,
                            "arguments": action.arguments,
                        },
                    }
                )
                first = one.receive_json()
            assert first["data"]["done"] is True
            assert first["data"]["reward"] == 1.0
            two.send_json({"type": "state"})
            independent = two.receive_json()
            assert independent["type"] == "state"
            assert independent["data"]["step_count"] == 0
            assert independent["data"]["episode_id"] == "second"
