"""Stateful local tool methods for TRL's environment_factory contract."""

from typing import Literal

from tracemedic.rl_incidents.environment import IncidentEnv
from tracemedic.rl_incidents.scenarios import Scenario


class IncidentToolFactory:
    """TRL creates one instance of this factory per sampled trajectory."""

    def __init__(self) -> None:
        self._incident: IncidentEnv | None = None

    def reset(self, *, scenario: Scenario | dict, **kwargs) -> str:
        if isinstance(scenario, dict):
            scenario = Scenario(**scenario)
        self._incident = IncidentEnv(scenario)
        return "\n\n" + self._incident.prompt

    def _action(self, name: str, **arguments) -> str:
        if self._incident is None:
            raise RuntimeError("Reset the incident before calling a tool")
        result = self._incident.step(name, arguments)
        return self._incident.observation(result)

    def get_reward(self) -> float:
        """Return the deterministic outcome through TRL's trainer-only hook."""
        if self._incident is None:
            raise RuntimeError("Reset the incident before measuring the outcome")
        return float(self._incident.score()["success"])

    def inspect(self, source: Literal["catalog", "table", "history"]) -> str:
        """Read a synthetic incident source.

        Args:
            source: The source name, either catalog, table, or history.
        """
        return self._action("inspect", source=source)

    def apply(self, fix: Literal["refresh", "patch", "rebuild"]) -> str:
        """Apply a repair to the current synthetic dashboard.

        Args:
            fix: The requested repair, either refresh, patch, or rebuild.
        """
        return self._action("apply", fix=fix)

    def verify(self) -> str:
        """Check the current dashboard after a repair."""
        return self._action("verify")

    def clarify(self, field: Literal["scope"]) -> str:
        """Ask the operator about missing incident information.

        Args:
            field: The missing field, scope.
        """
        return self._action("clarify", field=field)

    def finish(self, cause: Literal["stale", "rule"]) -> str:
        """Record a terminal diagnosis for the incident.

        Args:
            cause: The investigated cause, either stale or rule.
        """
        return self._action("finish", cause=cause)
