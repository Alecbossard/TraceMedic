"""OpenEnv's typed control plane for the local synthetic incident simulator."""

from typing import Any

from openenv.core.env_server import Action, Environment, Observation, State, create_app
from pydantic import Field

from tracemedic.models import ToolResult
from tracemedic.rl_incidents.environment import IncidentEnv
from tracemedic.rl_incidents.scenarios import Scenario, generate


class IncidentAction(Action):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class IncidentObservation(Observation):
    text: str
    result: ToolResult | None = None


class IncidentState(State):
    incident_id: str | None = None
    done: bool = False


class OpenEnvIncident(Environment[IncidentAction, IncidentObservation, IncidentState]):
    SUPPORTS_CONCURRENT_SESSIONS = True

    def __init__(self) -> None:
        super().__init__()
        self._incident: IncidentEnv | None = None
        self._state = IncidentState()

    def reset(
        self,
        seed: int | None = None,
        episode_id: str | None = None,
        *,
        scenario: Scenario | dict | None = None,
        **kwargs: Any,
    ) -> IncidentObservation:
        if scenario is None:
            scenario = generate("train", 1, 17 if seed is None else seed)[0]
        if isinstance(scenario, dict):
            scenario = Scenario(**scenario)
        self._incident = IncidentEnv(scenario)
        self._state = IncidentState(episode_id=episode_id or scenario.id, incident_id=scenario.id)
        return IncidentObservation(text=self._incident.prompt)

    def step(
        self,
        action: IncidentAction,
        timeout_s: float | None = None,
        **kwargs: Any,
    ) -> IncidentObservation:
        if self._incident is None:
            raise RuntimeError("Reset the incident before taking a step")
        was_done = self._state.done
        result = self._incident.step(action.name, action.arguments)
        if not was_done:
            self._state.step_count += 1
        self._state.done = self._incident.done
        reward = (
            float(self._incident.score()["success"]) if self._state.done and not was_done else 0.0
        )
        return IncidentObservation(
            text=self._incident.observation(result),
            result=result,
            done=self._state.done,
            reward=reward,
        )

    @property
    def state(self) -> IncidentState:
        return self._state.model_copy()


def create_incident_app():
    """Create the OpenEnv ASGI app for the loopback integration."""
    return create_app(
        OpenEnvIncident,
        IncidentAction,
        IncidentObservation,
        env_name="tracemedic-incidents",
        max_concurrent_envs=4,
        state_cls=IncidentState,
    )
