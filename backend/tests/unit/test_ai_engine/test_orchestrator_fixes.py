"""
Focused tests for fixed bugs in orchestrator.py:

1. _modifier_blocked_response returns response_type="itinerary" and includes
   a message key (previously had NameError on `optimized` and was missing `message`).

2. _handle_plan_trip returns response_type="clarification" when the pipeline
   produces no optimized itinerary (previously always "itinerary").
"""

import pytest


def _make_state_with_itinerary():
    """Create a ConversationState with a minimal itinerary."""
    from ai_engine.conversation.conversation_state import (
        ConversationPhase,
        ConversationState,
    )
    state = ConversationState()
    state.phase = ConversationPhase.ITINERARY_REVIEW
    state.slots.destination_city = "Cairo"
    state.slots.duration_days = 2
    state.slots.interests = ["culture"]
    state.slots.budget_level = "moderate"
    state.slots.pace = "moderate"
    state.slots.accommodation_preferences = ["hotel"]
    state.set_itinerary(
        {
            "destination": "Cairo",
            "duration_days": 2,
            "days": [
                {
                    "day_number": 1,
                    "theme": "Day 1",
                    "stops": [
                        {"id": "place_001", "name": "Egyptian Museum",
                         "category": "attraction", "sub_category": "museum",
                         "lat": 30.0, "lon": 31.0, "why_recommended": "Test",
                         "estimated_duration_minutes": 90,
                         "suggested_time_of_day": "morning"},
                        {"id": "place_002", "name": "Khan El Khalili",
                         "category": "attraction", "sub_category": "market",
                         "lat": 30.0, "lon": 31.0, "why_recommended": "Test",
                         "estimated_duration_minutes": 90,
                         "suggested_time_of_day": "afternoon"},
                    ],
                },
                {
                    "day_number": 2,
                    "theme": "Day 2",
                    "stops": [
                        {"id": "place_003", "name": "Pyramids of Giza",
                         "category": "attraction", "sub_category": "historic monument",
                         "lat": 29.0, "lon": 31.0, "why_recommended": "Test",
                         "estimated_duration_minutes": 90,
                         "suggested_time_of_day": "morning"},
                    ],
                },
            ],
        }
    )
    return state


# ── Bug #1: _modifier_blocked_response ──────────────────────────────────────


@pytest.mark.asyncio
async def test_modifier_blocked_response_returns_itinerary_type():
    """_modifier_blocked_response must return response_type="itinerary" and
    include a message key. Previously it raised NameError on `optimized` and
    was missing the "message" key."""
    from ai_engine.conversation.orchestrator import _modifier_blocked_response

    state = _make_state_with_itinerary()
    response = _modifier_blocked_response(
        state,
        modifier_note="Could not apply the requested change",
        image_features=None,
    )

    assert response["response_type"] == "itinerary"
    assert "message" in response
    assert response["message"] is not None
    assert "couldn't apply that change" in response["message"].lower()
    assert response["itinerary"] is state.itinerary
    assert "replace_itinerary_card" in response.get("ui", {}).get("actions", [])


@pytest.mark.asyncio
async def test_modifier_blocked_response_no_note():
    """_modifier_blocked_response with an empty modifier_note still returns
    response_type="itinerary" and a message."""
    from ai_engine.conversation.orchestrator import _modifier_blocked_response

    state = _make_state_with_itinerary()
    response = _modifier_blocked_response(
        state,
        modifier_note="",
        image_features=None,
    )

    assert response["response_type"] == "itinerary"
    assert "message" in response
    assert response["itinerary"] is state.itinerary


# ── Bug #2: _handle_plan_trip returns clarification when no itinerary ──────


@pytest.mark.asyncio
async def test_handle_plan_trip_no_itinerary_returns_clarification(monkeypatch):
    """_handle_plan_trip must return response_type="clarification" when the
    pipeline produces no optimized itinerary. Previously it always returned
    "itinerary"."""
    import ai_engine.conversation.orchestrator as orch

    # Mock trip_graph.ainvoke to return a state with no optimized itinerary
    async def _mock_graph_invoke(initial_state):
        return {
            "optimized_itinerary": None,
            "error": None,
            "is_valid": None,
            "validation": None,
            "candidate_places": None,
            "filtered_places": None,
            "agent_messages": [],
        }

    monkeypatch.setattr(orch.trip_graph, "ainvoke", _mock_graph_invoke)

    from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState

    state = ConversationState()
    state.phase = ConversationPhase.PLAN_GENERATION
    state.slots.destination_city = "Cairo"
    state.slots.duration_days = 2
    state.slots.interests = ["culture"]
    state.slots.budget_level = "moderate"
    state.slots.pace = "moderate"

    response = await orch._handle_plan_trip(
        user_id="test_user",
        user_message="plan a trip to cairo",
        extracted={"destination_city": "Cairo", "duration_days": "2"},
        image_features=None,
        state=state,
    )

    assert response["response_type"] == "clarification"
    assert response["itinerary"] is None
    assert "message" in response


@pytest.mark.asyncio
async def test_handle_plan_trip_with_itinerary_returns_itinerary(monkeypatch):
    """_handle_plan_trip must return response_type="itinerary" when the
    pipeline produces an optimized itinerary."""
    import ai_engine.conversation.orchestrator as orch

    async def _mock_graph_invoke(initial_state):
        return {
            "optimized_itinerary": {
                "destination": "Cairo",
                "duration_days": 2,
                "days": [
                    {
                        "day_number": 1,
                        "theme": "Day 1",
                        "stops": [
                            {"id": "place_001", "name": "Egyptian Museum",
                             "category": "attraction", "sub_category": "museum",
                             "lat": 30.0, "lon": 31.0, "why_recommended": "Test",
                             "estimated_duration_minutes": 90,
                             "suggested_time_of_day": "morning"},
                        ],
                    },
                ],
            },
            "error": None,
            "is_valid": True,
            "validation": {"is_valid": True, "score": 90, "issues": []},
            "candidate_places": None,
            "filtered_places": None,
            "agent_messages": [],
        }

    monkeypatch.setattr(orch.trip_graph, "ainvoke", _mock_graph_invoke)

    from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState

    state = ConversationState()
    state.phase = ConversationPhase.PLAN_GENERATION
    state.slots.destination_city = "Cairo"
    state.slots.duration_days = 2
    state.slots.interests = ["culture"]
    state.slots.budget_level = "moderate"
    state.slots.pace = "moderate"

    response = await orch._handle_plan_trip(
        user_id="test_user",
        user_message="plan a trip to cairo",
        extracted={"destination_city": "Cairo", "duration_days": "2"},
        image_features=None,
        state=state,
    )

    assert response["response_type"] == "itinerary"
    assert response["itinerary"] is not None
    assert "message" in response
