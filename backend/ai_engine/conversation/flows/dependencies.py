"""Explicit ports used by conversation workflows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class WorkflowDependencies:
    """External operations required by conversation workflows."""

    flight_search: Callable[..., Awaitable[Any]]
    hotel_search: Callable[..., Awaitable[Any]]
    session_manager_factory: Callable[[], Awaitable[Any]]


def default_workflow_dependencies() -> WorkflowDependencies:
    """Compose workflow ports from their owning infrastructure modules."""
    from ai_engine.agents.flight_selection_agent import search_flights_for_trip
    from ai_engine.agents.hotel_selection_agent import search_hotels_for_trip
    from ai_engine.conversation.redis_memory import get_session_manager

    return WorkflowDependencies(
        flight_search=search_flights_for_trip,
        hotel_search=search_hotels_for_trip,
        session_manager_factory=get_session_manager,
    )
