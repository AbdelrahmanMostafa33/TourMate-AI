"""
End-to-end test: Full flow — plan → approve → flight select → hotel select.

Simulates a multi-turn conversation via ``handle_chat()`` that exercises the
complete user journey:
  1. Slot filling (interests, preferences)
  2. Itinerary generation (planning → optimization → validation)
  3. Itinerary review → approval
  4. Flight search & selection
  5. Hotel search & selection
  6. Completion

External services (Duffel flight search, DB hotel search) are mocked so the
test is deterministic and doesn't require network access or a seeded database.
"""

import json
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uuid


MOCK_FLIGHT_DATE = date.today() + timedelta(days=30)


# ── Mock Data ──────────────────────────────────────────────────────────────────

MOCK_FLIGHT_OFFERS = [
    {
        "offer_index": 0,
        "airline_code": "EK",
        "airline_name": "Emirates",
        "flight_number": "EK123",
        "origin_iata": "DXB",
        "destination_iata": "CAI",
        "departure_at": f"{MOCK_FLIGHT_DATE.isoformat()}T08:00:00",
        "arrival_at": f"{MOCK_FLIGHT_DATE.isoformat()}T10:00:00",
        "departure_at_formatted": MOCK_FLIGHT_DATE.strftime("%b %d, 08:00"),
        "arrival_at_formatted": MOCK_FLIGHT_DATE.strftime("%b %d, 10:00"),
        "cabin_class": "ECONOMY",
        "total_price": 180.50,
        "currency": "EUR",
        "price_per_adult": "180.50",
        "stops": 0,
        "duration": "PT2H",
        "return_segments": [],
        "raw_offer": {"id": "1", "type": "flight-offer", "source": "GDS"},
    },
    {
        "offer_index": 1,
        "airline_code": "SV",
        "airline_name": "Saudi Arabian Airlines",
        "flight_number": "SV555",
        "origin_iata": "DXB",
        "destination_iata": "CAI",
        "departure_at": f"{MOCK_FLIGHT_DATE.isoformat()}T18:15:00",
        "arrival_at": f"{MOCK_FLIGHT_DATE.isoformat()}T23:15:00",
        "departure_at_formatted": MOCK_FLIGHT_DATE.strftime("%b %d, 18:15"),
        "arrival_at_formatted": MOCK_FLIGHT_DATE.strftime("%b %d, 23:15"),
        "cabin_class": "ECONOMY",
        "total_price": 228.71,
        "currency": "EUR",
        "price_per_adult": "228.71",
        "stops": 0,
        "duration": "PT5H",
        "return_segments": [],
        "raw_offer": {"id": "2", "type": "flight-offer", "source": "GDS"},
    },
]

MOCK_HOTEL_OFFERS = [
    {
        "id": "hotel_001",
        "name": "Steigenberger Tahrir",
        "category": "hotel",
        "sub_category": "hotel",
        "accommodation_type": "hotel",
        "lat": 30.0429,
        "lon": 31.2347,
        "rating": 4.3,
        "nightly_rate": 120.0,
        "amenities": ["wifi", "pool", "gym"],
        "address": "Cairo Downtown",
        "photos": [],
        "star_class": 4,
    },
    {
        "id": "hotel_002",
        "name": "Marriott Mena House",
        "category": "hotel",
        "sub_category": "resort",
        "accommodation_type": "resort",
        "lat": 29.9758,
        "lon": 31.1334,
        "rating": 4.6,
        "nightly_rate": 250.0,
        "amenities": ["wifi", "pool", "spa", "restaurant"],
        "address": "Pyramids Area, Giza",
        "photos": [],
        "star_class": 5,
    },
]


def build_planning_llm_response(num_days=3, num_stops_per_day=3):
    from ai_engine.schemas.planning_schema import Day, ItineraryPlan, Stop
    place_ids = ["place_001", "place_002", "place_003", "place_004"]
    days = []
    for day_num in range(1, num_days + 1):
        stops = []
        for i in range(num_stops_per_day):
            idx = (day_num - 1) * num_stops_per_day + i
            stops.append(Stop(
                id=place_ids[idx % len(place_ids)],
                why_recommended="Great spot",
                estimated_duration_minutes=90,
                suggested_time_of_day=["morning", "afternoon", "evening"][i % 3],
            ))
        days.append(Day(day_number=day_num, theme=f"Day {day_num}", stops=stops))
    return ItineraryPlan(destination="Cairo", duration_days=num_days, days=days)


_e2e_state = {"post_itinerary": False}


MOCK_CAIRO_PLACES = [
    {"id": "place_001", "name": "Egyptian Museum", "category": "attraction",
     "sub_category": "museum", "lat": 30.0478, "lon": 31.2336,
     "rating": 4.7, "popularity_score": 95, "interest_tags": ["history", "art"],
     "description": "World-famous museum", "review_count": 2000,
     "address": "Tahrir Square", "hours": {}, "photos": [], "maps_link": None},
    {"id": "place_002", "name": "Khan El Khalili", "category": "attraction",
     "sub_category": "market", "lat": 30.0476, "lon": 31.2611,
     "rating": 4.5, "popularity_score": 85, "interest_tags": ["history", "food"],
     "description": "Historic bazaar", "review_count": 1500,
     "address": "El Muezz St", "hours": {}, "photos": [], "maps_link": None},
    {"id": "place_003", "name": "Pyramids of Giza", "category": "attraction",
     "sub_category": "historic monument", "lat": 29.9792, "lon": 31.1342,
     "rating": 4.8, "popularity_score": 100, "interest_tags": ["history"],
     "description": "Ancient wonders", "review_count": 5000,
     "address": "Al Haram", "hours": {}, "photos": [], "maps_link": None},
    {"id": "place_004", "name": "Cairo Tower", "category": "attraction",
     "sub_category": "landmark", "lat": 30.0461, "lon": 31.2247,
     "rating": 4.3, "popularity_score": 70, "interest_tags": ["art"],
     "description": "Panoramic city views", "review_count": 800,
     "address": "Zamalek", "hours": {}, "photos": [], "maps_link": None},
    {"id": "place_005", "name": "Al-Azhar Mosque", "category": "attraction",
     "sub_category": "mosque", "lat": 30.0471, "lon": 31.2622,
     "rating": 4.6, "popularity_score": 80, "interest_tags": ["culture", "history"],
     "description": "Historic Islamic mosque", "review_count": 1200,
     "address": "Al-Azhar", "hours": {}, "photos": [], "maps_link": None},
    {"id": "place_006", "name": "Zooba Egyptian Restaurant", "category": "restaurant",
     "sub_category": "local cuisine", "lat": 30.0465, "lon": 31.2288,
     "rating": 4.4, "popularity_score": 75, "interest_tags": ["food"],
     "cuisine_type": "local cuisine",
     "description": "Authentic Egyptian food", "review_count": 600,
     "address": "Zamalek", "hours": {}, "photos": [], "maps_link": None},
]


class _MockSessionManager:
    """In-memory SessionManager mock for E2E tests without a Redis server."""

    def __init__(self):
        self._store: dict = {}
        self.is_connected = True

    async def connect(self):
        pass

    async def close(self):
        pass

    async def resume_or_create(self, user_id, session_id=None, recovery_state=None):
        from ai_engine.conversation.conversation_state import (
            ConversationPhase,
            ConversationState,
            TripSlots,
        )
        if session_id and session_id in self._store:
            return self._store[session_id]
        if recovery_state:
            state = ConversationState.from_dict(recovery_state)
            state.session_id = session_id or str(uuid.uuid4())
            self._store[state.session_id] = state
            return state
        slots = TripSlots(
            destination_city="Cairo",
            duration_days=3,
            interests=[],
        )
        state = ConversationState(
            session_id=session_id or str(uuid.uuid4()),
            user_id=user_id,
            phase=ConversationPhase.GREETING,
            slots=slots,
        )
        self._store[state.session_id] = state
        return state

    async def save(self, state):
        self._store[state.session_id] = state
        return True

    async def load(self, session_id):
        return self._store.get(session_id)

    async def extend_ttl(self, session_id):
        pass

    async def get_active_session(self, user_id):
        return None


def _mock_invoke_with_fallback(agent_role, messages, structured_output=None, **kwargs):
    if structured_output is not None:
        try:
            from ai_engine.schemas.planning_schema import ItineraryPlan
            if structured_output is ItineraryPlan:
                return build_planning_llm_response(num_days=3, num_stops_per_day=3)
        except Exception:
            pass
        try:
            from ai_engine.conversation.message_interpreter import ExtractedSlots, InterpreterOutput
            if structured_output is InterpreterOutput:
                msg_text = " ".join(str(getattr(m, "content", m)) for m in messages).lower()

                # ── Selections ──────────────────────────────────────────
                if "select flight" in msg_text:
                    import re as _re
                    mnum = _re.search(r"flight\s*(\d)", msg_text)
                    return InterpreterOutput(
                        action="select_flight",
                        extracted=ExtractedSlots(selected_flight_number=mnum.group(1) if mnum else "1"),
                        response="Flight selected.",
                    )
                if "select hotel" in msg_text:
                    import re as _re
                    mnum = _re.search(r"hotel\s*(\d)", msg_text)
                    return InterpreterOutput(
                        action="select_hotel",
                        extracted=ExtractedSlots(selected_hotel_number=mnum.group(1) if mnum else "1"),
                        response="Hotel selected.",
                    )

                # ── Flight search (origin / date) after itinerary ───────
                # Only force flight search once an itinerary exists; before
                # that, fall through to normal clarification/planning so the
                # greeting → slot_filling → itinerary flow is preserved.
                if _e2e_state["post_itinerary"] and (
                    any(kw in msg_text for kw in ("dubai", "fly from", "origin", "july", "jul ", "21"))
                ):
                    kw = {}
                    if any(k in msg_text for k in ("dubai", "fly from", "origin")):
                        kw["origin_city"] = "Dubai"
                    if any(k in msg_text for k in ("july", "jul ", "21")):
                        kw["travel_dates"] = MOCK_FLIGHT_DATE.isoformat()
                    return InterpreterOutput(
                        action="search_flights",
                        extracted=ExtractedSlots(**kw),
                        response="Searching flights...",
                    )

                # ── Approval after itinerary exists ─────────────────────
                if _e2e_state["post_itinerary"] and any(
                    kw in msg_text for kw in ("looks good", "approve", "sounds good", "that works", "perfect")
                ):
                    return InterpreterOutput(
                        action="approve_itinerary",
                        extracted=ExtractedSlots(),
                        response="Approved!",
                    )

                # ── Planning intent (requires interests) ────────────────
                if "nightlife" in msg_text or "culture" in msg_text:
                    _e2e_state["post_itinerary"] = True
                    return InterpreterOutput(
                        action="plan_trip",
                        extracted=ExtractedSlots(
                            destination_city="Cairo",
                            duration_days="3",
                            interests=["nightlife", "culture"],
                        ),
                        response="Great! Let me plan your trip.",
                    )
                return InterpreterOutput(
                    action="ask_clarification",
                    extracted=ExtractedSlots(destination_city="Cairo", duration_days="3"),
                    response="What interests do you have?",
                )
        except Exception:
            pass
    resp = MagicMock()
    resp.content = json.dumps({
        "action": "plan_trip",
        "extracted": {"destination_city": "Cairo", "duration_days": "3", "interests": ["nightlife", "culture"]},
        "response": "Great! Let me plan your trip.",
    })
    return resp


# ═══════════════════════════════════════════════════════════════════════════════
# Full-Flow E2E Test
# ═══════════════════════════════════════════════════════════════════════════════


class TestFullFlowE2E:
    """Simulate the complete user journey: plan → approve → flight → hotel → done."""

    @pytest.mark.asyncio
    async def test_full_flow_plan_approve_flight_hotel(self):
        """
        Full flow smoke test:

        1. Plan a 3-day Cairo trip (with interests)
        2. Approve the itinerary
        3. Search and select a flight (Dubai → Cairo)
        4. See hotel options
        5. Select a hotel
        6. Verify COMPLETED phase
        """
        # ── Patch external services ──────────────────────────────────────
        with (
            patch(
                "ai_engine.agents.flight_selection_agent.search_flights_for_trip",
                new=AsyncMock(return_value=MOCK_FLIGHT_OFFERS),
            ),
            patch(
                "ai_engine.agents.hotel_selection_agent.search_hotels_for_trip",
                new=AsyncMock(return_value=MOCK_HOTEL_OFFERS),
            ),
            patch(
                "ai_engine.conversation.redis_memory.get_session_manager",
                new=AsyncMock(return_value=_MockSessionManager()),
            ),
            patch(
                "ai_engine.services.place_retriever.get_places_for_city",
                new=AsyncMock(return_value=MOCK_CAIRO_PLACES),
            ),
            patch(
                "ai_engine.graph.nodes.optimize_route",
                new=AsyncMock(return_value={
                    "optimized_itinerary": {
                        "destination": "Cairo",
                        "duration_days": 3,
                        "days": [
                            {"day_number": 1, "theme": "Day 1", "stops": [
                                {"id": "place_001", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "morning"},
                                {"id": "place_002", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "afternoon"},
                                {"id": "place_006", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "evening"},
                            ]},
                            {"day_number": 2, "theme": "Day 2", "stops": [
                                {"id": "place_003", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "morning"},
                                {"id": "place_004", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "afternoon"},
                                {"id": "place_005", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "evening"},
                            ]},
                            {"day_number": 3, "theme": "Day 3", "stops": [
                                {"id": "place_001", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "morning"},
                                {"id": "place_006", "why_recommended": "Great", "estimated_duration_minutes": 90, "suggested_time_of_day": "afternoon"},
                            ]},
                        ],
                    }
                }),
            ),
            patch(
                "ai_engine.services.candidate_scorer.load_place_embeddings",
                return_value={},
            ),
            patch(
                "ai_engine.services.candidate_scorer.embed_query_async",
                return_value=None,
            ),
            patch("ai_engine.agents.edit_classifier_agent.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
            patch("ai_engine.agents.itinerary_modifier_agent.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
            patch("ai_engine.agents.planning_agent.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
            patch("ai_engine.agents.preference_reranker_agent.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
            patch("ai_engine.conversation.message_interpreter.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
            patch("ai_engine.services.itinerary_validator.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
            patch("ai_engine.services.place_extractor.invoke_with_fallback", new=AsyncMock(side_effect=_mock_invoke_with_fallback)),
        ):
            # ── Import handle_chat after patching ────────────────────────
            from ai_engine.conversation.orchestrator import handle_chat
            from ai_engine.conversation.redis_memory import get_session_manager

            user_id = f"e2e_full_flow_{uuid.uuid4().hex[:8]}"
            session_id = None

            # ── Track state across turns ─────────────────────────────────
            itinerary_generated = False
            flight_seen = False
            hotel_seen = False
            completed = False
            last_turn_phase = None

            # ── Turn 1: Start planning ───────────────────────────────────
            result = await handle_chat(
                user_id=user_id,
                user_message="plan a 3-day trip to cairo",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            # Should ask for interests / preferences
            print(f"  Turn 1 phase={result.get('phase')} response_type={result.get('response_type')}")

            # ── Turn 2: Provide interests ────────────────────────────────
            result = await handle_chat(
                user_id=user_id,
                user_message="nightlife, culture",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            itinerary = result.get("itinerary")
            if itinerary:
                itinerary_generated = True
                print(f"  Turn 2: itinerary generated with {len(itinerary.get('days', []))} days")
            print(f"  Turn 2 phase={result.get('phase')} response_type={result.get('response_type')}")

            # Verify we eventually get an itinerary
            # (may need a few clarification turns for budget, pace, etc.)
            max_turns = 10
            for turn in range(3, max_turns + 1):
                if not itinerary_generated:
                    # The system may ask clarifying questions — just answer
                    phase = result.get("phase", "")
                    response_type = result.get("response_type", "")
                    msg = result.get("message", "")

                    if phase == "slot_filling" and response_type == "clarification":
                        # Answer with generic preference
                        answer = "moderate budget, cultural"
                        result = await handle_chat(
                            user_id=user_id,
                            user_message=answer,
                            session_id=session_id,
                        )
                        session_id = result.get("session_id", session_id)
                        last_turn_phase = result.get("phase", "")
                        itinerary = result.get("itinerary")
                        if itinerary:
                            itinerary_generated = True
                            print(f"  Turn {turn}: itinerary generated!")
                    elif phase == "itinerary_review":
                        itinerary_generated = True
                        print(f"  Turn {turn}: in itinerary_review (has itinerary)")
                        break
                    else:
                        # Any other response — continue
                        print(f"  Turn {turn}: phase={phase} type={response_type}")
                        result = await handle_chat(
                            user_id=user_id,
                            user_message="moderate",
                            session_id=session_id,
                        )
                        session_id = result.get("session_id", session_id)
                        last_turn_phase = result.get("phase", "")
                else:
                    break

            # We should now be in itinerary_review with an itinerary
            assert itinerary_generated, "Itinerary should have been generated"

            # Verify phase is itinerary_review
            print(f"  Current phase={last_turn_phase}")

            # ── Turn N: Approve the itinerary ────────────────────────────
            # This transitions to FLIGHT_SELECTION
            result = await handle_chat(
                user_id=user_id,
                user_message="looks good",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            print(f"  After approve: phase={last_turn_phase} response_type={result.get('response_type')}")

            # Verify we're in FLIGHT_SELECTION or the system asked about origin
            # (sometimes the orchestrator asks "where are you flying from?")
            assert last_turn_phase in (
                "flight_selection", "itinerary_review"
            ), f"Expected flight_selection or itinerary_review, got {last_turn_phase}"

            # ── Turn N+1: Say we're flying from Dubai ────────────────────
            result = await handle_chat(
                user_id=user_id,
                user_message="from dubai",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            print(f"  After origin: phase={last_turn_phase} response_type={result.get('response_type')}")

            # ── Turn N+2: Say departure date ─────────────────────────────
            result = await handle_chat(
                user_id=user_id,
                user_message="on july 21",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            flight_search_results = result.get("flight_search_results")
            if flight_search_results:
                flight_seen = True
            print(f"  After date: phase={last_turn_phase} flight_options_present={flight_seen}")

            # A multi-day trip gets an inferred return date, which the flow
            # asks the user to confirm before it searches Duffel. Accept that
            # date so this test exercises the actual search path.
            if (
                not flight_seen
                and "does that work" in (result.get("message") or "").lower()
            ):
                result = await handle_chat(
                    user_id=user_id,
                    user_message="yes",
                    session_id=session_id,
                )
                session_id = result.get("session_id", session_id)
                last_turn_phase = result.get("phase", "")
                flight_search_results = result.get("flight_search_results")
                if flight_search_results:
                    flight_seen = True
                print(
                    f"  After return-date confirmation: phase={last_turn_phase} "
                    f"flight_options_present={flight_seen}"
                )

            # If the system asks for more details (dates, origin), provide them
            for turn in range(11, 15):
                if not flight_seen and last_turn_phase == "flight_selection":
                    phase = result.get("phase", "")
                    response_type = result.get("response_type", "")
                    msg = (result.get("message") or "").lower()

                    if "origin" in msg or "departure" in msg or "fly from" in msg:
                        result = await handle_chat(
                            user_id=user_id,
                            user_message="dubai",
                            session_id=session_id,
                        )
                    elif "date" in msg or "when" in msg or "july" in msg:
                        result = await handle_chat(
                            user_id=user_id,
                            user_message="july 21",
                            session_id=session_id,
                        )
                    else:
                        # Try generic flight search trigger
                        result = await handle_chat(
                            user_id=user_id,
                            user_message="dubai on july 21",
                            session_id=session_id,
                        )

                    session_id = result.get("session_id", session_id)
                    last_turn_phase = result.get("phase", "")
                    flight_search_results = result.get("flight_search_results")
                    if flight_search_results:
                        flight_seen = True
                    print(f"  Turn {turn}: phase={last_turn_phase} flight_seen={flight_seen}")
                else:
                    break

            assert flight_seen or last_turn_phase in ("hotel_selection", "completed"), (
                f"Should have seen flight options or moved to hotels, phase={last_turn_phase}"
            )

            # ── Turn N+3: Select flight (by number or name) ──────────────
            result = await handle_chat(
                user_id=user_id,
                user_message="select flight 1",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            hotel_suggestions = (
                (result.get("itinerary") or {}).get("accommodation_suggestions", [])
            )
            if hotel_suggestions:
                hotel_seen = True
            print(f"  After select flight: phase={last_turn_phase} hotels_in_response={hotel_seen}")

            # If the system struggled to parse "select flight 1", try by name
            if not hotel_seen and last_turn_phase == "flight_selection":
                result = await handle_chat(
                    user_id=user_id,
                    user_message="I'll take the emirates flight",
                    session_id=session_id,
                )
                session_id = result.get("session_id", session_id)
                last_turn_phase = result.get("phase", "")
                hotel_suggestions = (
                    (result.get("itinerary") or {}).get("accommodation_suggestions", [])
                )
                if hotel_suggestions:
                    hotel_seen = True
                print(f"  After retry select: phase={last_turn_phase} hotels={hotel_seen}")

            # After flight selection, we should be in HOTEL_SELECTION
            # with hotel options shown
            assert last_turn_phase in ("hotel_selection", "booking", "completed", "flight_selection"), (
                f"Expected hotel_selection/booking/completed, got {last_turn_phase}"
            )

            # ── Turn N+4: Select hotel ───────────────────────────────────
            result = await handle_chat(
                user_id=user_id,
                user_message="select hotel 1",
                session_id=session_id,
            )
            session_id = result.get("session_id", session_id)
            last_turn_phase = result.get("phase", "")
            completed = last_turn_phase == "completed"
            print(f"  After select hotel: phase={last_turn_phase} completed={completed}")

            # ── Final assertions ─────────────────────────────────────────
            assert itinerary_generated, "Must have generated an itinerary"
            assert flight_seen, "Should have seen flight options"
            assert hotel_seen, "Should have seen hotel suggestions"
            # Hotel selection transitions to BOOKING (payment confirmation)
            assert last_turn_phase == "booking", (
                f"Expected final phase 'booking', got '{last_turn_phase}'"
            )

            # Log success details
            print()
            print("=" * 60)
            print("Full flow E2E test: ALL PHASES COMPLETED")
            print(f"  Itinerary: generated")
            print(f"  Flight options: shown ({len(MOCK_FLIGHT_OFFERS)} offers)")
            print(f"  Hotel options: shown ({len(MOCK_HOTEL_OFFERS)} hotels)")
            print(f"  Final phase: {last_turn_phase}")
            print("=" * 60)

            # Cleanup
            manager = await get_session_manager()
            await manager.close()
