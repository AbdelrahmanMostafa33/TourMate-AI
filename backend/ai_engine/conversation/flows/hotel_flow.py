"""Hotel search, selection, and booking handoff flow."""

import logging
from typing import Optional

from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.agents.hotel_selection_agent import (
    extract_hotel_selection as hs_extract_selection,
)
from ai_engine.conversation.orchestrator_rules import (
    _apply_accommodation_change,
    _format_hotel_options,
    _is_accommodation_type_change,
)
from ai_engine.conversation.orchestrator_response_helpers import _build_booking_data
from ai_engine.conversation.flows.dependencies import (
    WorkflowDependencies,
    default_workflow_dependencies,
)
from ai_engine.tools.slot_normalizer import map_accommodation_to_type

logger = logging.getLogger(__name__)

async def _run_hotel_selection_and_present(
    state: ConversationState,
    effective_message: str,
    image_features: Optional[VisionFeatures],
    acc_type_change: str | None = None,
    star_class_change: int | None = None,
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    """Run the hotel selection agent and present hotel options to the user.

    This is called when transitioning from FLIGHT_SELECTION to HOTEL_SELECTION,
    or when the user approves from ITINERARY_REVIEW with no flights needed.

    If ``acc_type_change`` and ``star_class_change`` are provided, they are
    used directly (no re-detection needed).  This avoids duplicate calls to
    ``_is_accommodation_type_change`` when the caller has already detected
    the change.
    """
    dependencies = dependencies or default_workflow_dependencies()

    # Check if the user's message implies an accommodation type change
    # (only re-detect if the caller hasn't already done so)
    if acc_type_change is None and star_class_change is None:
        acc_type_change, star_class_change = _is_accommodation_type_change(
            effective_message,
            current_preferences=state.slots.accommodation_preferences,
        ) or (None, None)
    if acc_type_change or star_class_change is not None:
        logger.info(
            "[ConversationAgent] Accommodation type change '%s' intercepted during approval",
            acc_type_change,
        )
        _apply_accommodation_change(state.slots, acc_type_change, star_class=star_class_change)

    # ── Search hotels directly from the DB (like flights) ─────────
    hotel_agent_msgs: list[str] = []
    if state.itinerary:
        city = state.slots.destination_city or state.itinerary.get("destination", "")
        if city:
            acc_prefs = state.slots.accommodation_preferences or []
            accommodation_type = None
            if acc_prefs:
                accommodation_type = map_accommodation_to_type(acc_prefs)

            hotels = await dependencies.hotel_search(
                city=city,
                accommodation_type=accommodation_type,
                preferred_star_class=state.slots.preferred_hotel_star_class,
                budget_level=state.slots.budget_level,
                max_results=10,
            )

            state.slots.hotel_search_results = hotels
            # Populate itinerary.accommodation_suggestions for Flutter compat
            state.itinerary["accommodation_suggestions"] = [
                {
                    "id": h.get("id", ""),
                    "name": h.get("name", ""),
                    "sub_category": h.get("sub_category", ""),
                    "accommodation_type": h.get("accommodation_type", "hotel"),
                    "lat": h.get("lat", 0),
                    "lon": h.get("lon", 0),
                    "rating": h.get("rating", 0),
                    "why_recommended": (
                        f"{h.get('accommodation_type', 'Hotel').capitalize()} "
                        f"near your route."
                    ),
                    "nightly_rate": h.get("nightly_rate", 0),
                    "address": h.get("address", ""),
                    "photos": (h.get("photos") or [])[:1],
                }
                for h in hotels
            ]
            hotel_agent_msgs.append(
                f"[HotelAgent] Found {len(hotels)} hotels in {city}"
            )
            logger.info(
                "[HotelAgent] Found %d hotels in '%s'", len(hotels), city,
            )

    # ── Accommodation type change during approval ────────────
    if acc_type_change or star_class_change is not None:
        change_desc = acc_type_change or f"{star_class_change}-star"
        if state.itinerary and state.itinerary.get("accommodation_suggestions"):
            count = len(state.itinerary["accommodation_suggestions"])
            return {
                "response_type": "chat",
                "message": (
                    f"Updated your accommodation to {change_desc}. "
                    f"I found {count} option{'s' if count != 1 else ''}."
                ),
                "itinerary": state.itinerary,
                "image_features": image_features,
                "agent_messages": hotel_agent_msgs,
                "accommodation_preferences": state.slots.accommodation_preferences or [],
            }
        else:
            return {
                "response_type": "chat",
                "message": f"Updated your accommodation to {change_desc}. "
                          "You can approve or modify further.",
                "itinerary": None,
                "image_features": image_features,
            }

    # Transition to hotel selection phase — user picks their preferred hotel
    state.transition_to(ConversationPhase.HOTEL_SELECTION)
    hotel_prompt = _format_hotel_options(state.itinerary)

    # If the user has a selected flight, mention it
    flight_note = ""
    if state.slots.selected_flight_offer:
        flight = state.slots.selected_flight_offer
        airline = flight.get("airline_name", flight.get("airline_code", ""))
        flight_num = flight.get("flight_number", "")
        flight_note = (
            f"✈️ Your flight ({airline} {flight_num}) is noted. "
            f"You can book it through the payment section.\n\n"
        )

    message = (
        f"{flight_note}Here are the hotel options:\n\n"
        f"{hotel_prompt}\n"
        f"Which hotel would you like to stay at? You can pick by number, "
        f"name, or just say 'looks good' to go with the first option."
    )
    return {
        "response_type": "chat",
        "message": message,
        "itinerary": state.itinerary,
        "image_features": image_features,
        "agent_messages": hotel_agent_msgs,
        "accommodation_preferences": state.slots.accommodation_preferences or [],
    }

async def _handle_select_hotel(
    state: ConversationState,
    effective_message: str,
    router_result,
    image_features: Optional[VisionFeatures],
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    """Handle user's hotel selection during HOTEL_SELECTION phase.

    The message interpreter extracts ``selected_hotel_name`` and/or
    ``selected_hotel_number`` from the user's message.  We match these
    against ``accommodation_suggestions`` to pick the chosen hotel,
    then finalize the itinerary and transition to COMPLETED.

    If the user instead requests a change of accommodation type
    (e.g. "provide resorts"), we intercept it here and re-run
    hotel selection with the updated preference.

    Pure star-class requests (e.g. "provide 4-star hotels" when hotels
    are already preferred) are also intercepted and re-run hotel selection
    with the updated star class without triggering a false type change.
    """
    dependencies = dependencies or default_workflow_dependencies()

    # Check for star class change first
    # The message interpreter already extracts preferred_hotel_star_class
    # and merges it into state.slots.  Compare against the extracted value
    # from this turn to detect star class changes.
    extracted_star = router_result.extracted.get("preferred_hotel_star_class")
    current_star = state.slots.preferred_hotel_star_class
    star_class_changed = (
        extracted_star is not None
        and extracted_star != current_star
    )
    if star_class_changed:
        logger.info(
            "[SelectHotel] Star class change: %d -> %d re-running hotel selection",
            current_star, extracted_star,
        )
        state.slots.preferred_hotel_star_class = extracted_star
        return await _run_hotel_selection_and_present(
            state, effective_message, image_features,
            star_class_change=extracted_star,
            dependencies=dependencies,
        )

    # Check for accommodation type change
    acc_type_change, star_class_change = _is_accommodation_type_change(
        effective_message,
        current_preferences=state.slots.accommodation_preferences,
    ) or (None, None)
    if acc_type_change or star_class_change is not None:
        logger.info(
            "[SelectHotel] Accommodation type change '%s' intercepted re-running hotel selection",
            acc_type_change,
        )
        return await _run_hotel_selection_and_present(
            state, effective_message, image_features,
            acc_type_change=acc_type_change,
            star_class_change=star_class_change,
            dependencies=dependencies,
        )

    extracted = router_result.extracted
    selected_name = extracted.get("selected_hotel_name", "")
    selected_number = extracted.get("selected_hotel_number")

    hotels = (state.itinerary or {}).get("accommodation_suggestions", [])
    chosen = None

    if selected_number is not None and 1 <= selected_number <= len(hotels):
        # User picked by number (e.g. "hotel 2")
        chosen = hotels[selected_number - 1]
        logger.info("[SelectHotel] User picked by number %d → %s", selected_number, chosen.get("name", "?"))
    elif selected_name:
        # User picked by name — try fuzzy match
        name_lower = selected_name.lower()
        for hotel in hotels:
            h_name = (hotel.get("name") or "").lower()
            if name_lower in h_name or h_name in name_lower:
                chosen = hotel
                logger.info("[SelectHotel] User picked by name '%s' → %s", selected_name, hotel.get("name", "?"))
                break

    if not chosen:
        # Fallback: try matching keywords from user's message in hotel names
        msg_lower = effective_message.lower()
        for hotel in hotels:
            h_name = (hotel.get("name") or "").lower()
            # Check if any word from the hotel name appears in the message
            name_words = set(h_name.split())
            msg_words = set(msg_lower.split())
            overlap = name_words & msg_words
            if len(overlap) >= 2:
                chosen = hotel
                logger.info("[SelectHotel] Fallback keyword match → %s", hotel.get("name", "?"))
                break

    if not chosen:
        # Last resort: pick the first hotel
        chosen = hotels[0] if hotels else None
        if chosen:
            logger.info("[SelectHotel] No match found — defaulting to first hotel: %s", chosen.get("name", "?"))

    if chosen:
        state.itinerary["selected_hotel"] = chosen

    # ── Transition to BOOKING phase — present booking choices ──────────
    state.transition_to(ConversationPhase.BOOKING)

    # Build a summary of everything that was selected
    hotel_name = chosen["name"] if chosen else "Selected hotel"
    flight_info = state.slots.selected_flight_offer
    flight_line = ""
    if flight_info:
        airline = flight_info.get("airline_name", flight_info.get("airline_code", "?"))
        fnum = flight_info.get("flight_number", "?")
        price = flight_info.get("total_price", 0)
        currency = flight_info.get("currency", "")
        flight_line = f"✈️ **Flight:** {airline} {fnum} — {price} {currency}\n"

    message = (
        f"✅ **Your trip is all set!**\n\n"
        f"🏨 **Hotel:** {hotel_name}\n"
        f"{flight_line}\n"
        f"📅 **Duration:** {state.slots.duration_days or '?'} days in {state.slots.destination_city or 'your destination'}\n\n"
        f"Would you like to proceed to payment now?\n\n"
        f"**1️⃣** 💳 Pay Now — Book everything and pay\n"
        f"**2️⃣** ⏸ Do it later — I'll book through the app"
    )

    # Build structured booking data for Flutter
    booking_data = _build_booking_data(state)

    return {
        "response_type": "booking",
        "message": message,
        "itinerary": state.itinerary,
        "image_features": image_features,
        "booking_data": booking_data,
        "agent_messages": [f"[HotelSelector] User chose: {hotel_name}"],
    }
