from typing import Iterator

from app.agents.base import BaseAgent


class AgentRegistry:
    """Maps repo name -> sub agent. The master agent only knows this class."""

    def __init__(self) -> None:
        self._agents: dict[str, BaseAgent] = {}

    def register(self, agent: BaseAgent) -> None:
        if agent.name in self._agents:
            raise ValueError(f"Duplicate agent name '{agent.name}' (check repos.yaml)")
        self._agents[agent.name] = agent

    def get(self, name: str) -> BaseAgent:
        if name not in self._agents:
            raise KeyError(f"Unknown agent '{name}'. Available: {', '.join(self._agents)}")
        return self._agents[name]

    def names(self) -> list[str]:
        return list(self._agents)

    def all(self) -> list[BaseAgent]:
        return list(self._agents.values())

    def catalog(self) -> list[tuple[str, str]]:
        """(name, description) pairs: the only thing the router sees."""
        return [(a.name, a.description) for a in self._agents.values()]

    def __len__(self) -> int:
        return len(self._agents)

    def __iter__(self) -> Iterator[BaseAgent]:
        return iter(self._agents.values())
