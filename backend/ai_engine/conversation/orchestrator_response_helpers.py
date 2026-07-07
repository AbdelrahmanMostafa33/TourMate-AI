"""Response construction and presentation helpers for the conversation orchestrator."""

import logging
from typing import Any, Dict, Optional

from ai_engine.agents.preference_reranker_agent import apply_preference_adjustments
from ai_engine.conversation.conversation_state import (
    ConversationPhase,
    ConversationState,
    TripSlots,
)

logger = logging.getLogger(__name__)

def _card_backed_itinerary_response(response: dict) -> bool:
    """Return True when the itinerary should be rendered as a UI card."""
    if not response.get("itinerary"):
        return False
    ui = response.get("ui") or {}
    actions = ui.get("actions", []) if isinstance(ui, dict) else []
    return (
        response.get("response_type") == "itinerary"
        or "replace_itinerary_card" in actions
    )


def _image_features_have_signal(features) -> bool:
    if not features:
        return False
    if hasattr(features, "model_dump"):
        features = features.model_dump()
    if not isinstance(features, dict):
        return False
    return (
        features.get("confidence") in ("high", "medium")
        and bool(features.get("interests"))
    )


def _build_preference_summary(slots) -> dict:
    """Build a compact summary of user preferences for display in the pre-itinerary message."""
    summary: Dict[str, Any] = {}
    if slots.interests:
        summary["interests"] = slots.interests[:5]
    if slots.travel_style:
        summary["travel_style"] = slots.travel_style
    if slots.pace:
        summary["pace"] = slots.pace
    if slots.budget_level:
        summary["budget_level"] = slots.budget_level
    if slots.food_preferences:
        summary["food_preferences"] = slots.food_preferences[:3]
    return summary


def _itinerary_summary(itinerary: dict, *, updated: bool = False, preference_summary: dict | None = None) -> str:
    destination = itinerary.get("destination") or "your destination"
    days = itinerary.get("days", [])
    day_count = len(days) or itinerary.get("duration_days")
    stop_count = sum(len(day.get("stops", [])) for day in days)

    day_label = f"{day_count}-day " if day_count else ""
    prefix = "Your updated" if updated else "Here is your"
    message = f"{prefix} {day_label}{destination} itinerary."

    # Add a preference summary that explains what the itinerary was based on
    if preference_summary and not updated:
        pref_parts = []
        interests = preference_summary.get("interests", [])
        style = preference_summary.get("travel_style", "")
        pace = preference_summary.get("pace", "")
        budget = preference_summary.get("budget_level", "")

        if interests:
            pref_parts.append(f"based on your interest in {', '.join(interests)}")
        if style:
            pref_parts.append(f"{style} style")
        if pace:
            pref_parts.append(f"at a {pace} pace")
        if budget:
            pref_parts.append(f"with a {budget} budget")

        food_prefs = preference_summary.get("food_preferences", [])
        if food_prefs:
            pref_parts.append(f"with a taste for {', '.join(food_prefs)}")

        if pref_parts:
            message += f" I designed this {', '.join(pref_parts)}."

    if stop_count:
        message += f" Review the {stop_count} planned stops in the card below."
    else:
        message += " Review the card below."
    return message


def _extract_warning_note(message: str) -> str:
    """Keep important failure notes while stripping detailed card-like text."""
    lower = message.lower()
    for marker in (
        "i couldn't apply that change",
        "i could not apply that change",
        "note:",
        "warning:",
    ):
        idx = lower.find(marker)
        if idx >= 0:
            return message[idx:].strip()
    return ""


def _looks_like_detailed_itinerary_text(message: str) -> bool:
    lower = message.lower()
    markers = ("day ", "where to stay", "chosen hotel", "personalized")
    return len(message) > 300 or ("\n" in message and any(marker in lower for marker in markers))


def _display_message_for_response(response: Optional[dict], phase_value: str) -> str:
    """Return the text that should be streamed beside structured UI cards."""
    if not response:
        return "I'm here to help!"

    message = response.get("message") or "I'm here to help!"
    itinerary = response.get("itinerary") if isinstance(response.get("itinerary"), dict) else None
    response_type = response.get("response_type")

    if response.get("booking_data"):
        if response_type == "booking_confirmed":
            return "Your trip is confirmed. You can proceed to payment through the app."
        return "Your trip is all set. Choose whether to pay now or book later."

    flight_results = response.get("flight_search_results") or []
    if flight_results:
        count = len(flight_results)
        option_label = "option" if count == 1 else "options"
        trip_type = response.get("trip_type")
        depart = response.get("departure_date")
        ret = response.get("return_date")
        if trip_type or depart:
            parts = [f"I found {count} {trip_type or 'flight'} {option_label}"]
            if depart:
                parts.append(f"departing {depart}")
                if ret:
                    parts.append(f"returning {ret}")
                elif trip_type == "one-way":
                    parts.append("(one-way)")
            parts.append("Choose one from the card below.")
            return " · ".join(parts)
        return f"I found {count} flight {option_label}. Choose one from the card below."

    if itinerary and phase_value == ConversationPhase.HOTEL_SELECTION.value:
        hotels = itinerary.get("accommodation_suggestions", [])
        if hotels:
            count = len(hotels)
            option_label = "option" if count == 1 else "options"
            return f"I found {count} hotel {option_label}. Choose one from the card below."

    if itinerary and _card_backed_itinerary_response(response):
        warning = _extract_warning_note(message)
        if warning:
            return f"I kept the itinerary card below unchanged. {warning}"
        if not _looks_like_detailed_itinerary_text(message):
            return message
        updated = "updated" in message.lower()
        return _itinerary_summary(itinerary, updated=updated, preference_summary=response.get("preference_summary"))

    if _image_features_have_signal(response.get("image_features")):
        return "I analyzed your photo and found travel preferences you can review below."

    return message


async def _stream_text(text: str):
    lines = text.split("\n")
    for i, line in enumerate(lines):
        # Preserve leading whitespace for indentation
        leading = len(line) - len(line.lstrip())
        indent = line[:leading]
        words = line.strip().split()
        for j, word in enumerate(words):
            content = (indent if j == 0 else "") + word + " "
            yield {"type": "text", "content": content}
        if i < len(lines) - 1:
            yield {"type": "text", "content": "\n"}


# ── Image Review Helpers ─────────────────────────────────────────────────────


def _build_image_review_message(features) -> str:
    """Build a detailed image review message showing what was extracted.

    Shows interests, food_preferences, environment_type, and vibe.
    Does NOT show pace, budget_level, or travel_style per user request.
    """
    bits = []
    if features.interests:
        bits.append(f"• You seem interested in: **{', '.join(features.interests[:5])}**")
    if features.food_preferences:
        bits.append(f"• You might enjoy: **{', '.join(features.food_preferences[:3])}** cuisine")
    if features.environment_type:
        bits.append(f"• The setting looks like: **{features.environment_type}**")
    if features.vibe:
        bits.append(f"• Overall vibe: *\"{features.vibe}\"*")

    if not bits:
        return (
            "I've analyzed your photo, but I couldn't identify specific travel preferences "
            "from it. Would you like to tell me what kind of trip you're looking for, "
            "or would you like to try uploading a different photo?"
        )

    message = "I've analyzed your photo! Here's what stands out:\n\n"
    message += "\n".join(bits)
    message += (
        "\n\nWould you like me to plan a trip based on these preferences? "
        "Just say **'yes'** to go ahead, **'no thanks'** to start fresh, "
        "or tell me what you'd like to change."
    )
    return message


def _build_image_review_retry_message(pending: dict) -> str:
    """Build a retry message when the user's response is unclear."""
    bits = []
    interests = pending.get("interests", [])
    food_prefs = pending.get("food_preferences", [])
    env = pending.get("environment_type")
    vibe = pending.get("vibe")

    if interests:
        bits.append(f"interested in {', '.join(interests[:5])}")
    if food_prefs:
        bits.append(f"enjoying {', '.join(food_prefs[:3])} cuisine")
    if env:
        bits.append(f"a {env} setting")
    if vibe:
        bits.append(f'a "{vibe}" vibe')

    hint = ", ".join(bits) if bits else "some preferences from your photo"

    return (
        f"I'm not sure if that's a yes or no. Based on your photo, I noticed you seem "
        f"{hint}. "
        f"Would you like me to plan a trip based on these preferences? "
        f"Just say **'yes'** to go ahead, **'no thanks'** to start fresh, "
        f"or tell me what you'd like to change."
    )


def _fuse_pending_image_features(state, pending: dict) -> None:
    """Merge stored VisionFeatures dict into the conversation state slots.

    This is called when the user confirms the image review, fusing the
    extracted preferences (interests, food, travel_style, pace, budget)
    into the trip slots so downstream planning uses them.
    """
    # ── Merge interests (union, no duplicates) ─────────────────────────────
    img_interests = pending.get("interests", [])
    if img_interests:
        existing = state.slots.interests or []
        existing_lower = {i.lower() for i in existing}
        for interest in img_interests:
            if interest.lower() not in existing_lower:
                existing.append(interest)
                existing_lower.add(interest.lower())
        state.slots.interests = existing

    # ── Merge food preferences (union, no duplicates) ──────────────────────
    img_food = pending.get("food_preferences", [])
    if img_food:
        existing = state.slots.food_preferences or []
        existing_lower = {f.lower() for f in existing}
        for pref in img_food:
            if pref.lower() not in existing_lower:
                existing.append(pref)
                existing_lower.add(pref.lower())
        state.slots.food_preferences = existing

    # ── Merge scalar fields (only if image provides a non-None value) ─────────
    scalar_map = {
        "travel_style": "travel_style",
        "pace": "pace",
        "budget_level": "budget_level",
    }
    for img_key, slot_attr in scalar_map.items():
        val = pending.get(img_key)
        if val is not None and not getattr(state.slots, slot_attr, None):
            setattr(state.slots, slot_attr, val)

    logger.info(
        "[ImageReview] Fused pending image features: %d interests, %d food_prefs, "
        "style=%s, pace=%s, budget=%s",
        len(img_interests),
        len(img_food),
        pending.get("travel_style"),
        pending.get("pace"),
        pending.get("budget_level"),
    )


def _build_booking_data(state: ConversationState) -> dict:
    itinerary = state.itinerary or {}
    selected_hotel = itinerary.get("selected_hotel", {})
    flight = state.slots.selected_flight_offer

    flight_cost = 0.0
    flight_currency = "USD"
    if flight:
        try:
            flight_cost = float(flight.get("total_price", 0))
        except (ValueError, TypeError):
            flight_cost = 0.0
        flight_currency = flight.get("currency", "USD") or "USD"

    hotel_cost = 0.0
    if selected_hotel:
        try:
            hotel_cost = float(selected_hotel.get("nightly_rate", 0))
        except (ValueError, TypeError):
            hotel_cost = 0.0
        if state.slots.duration_days and hotel_cost > 0:
            hotel_cost = hotel_cost * state.slots.duration_days

    currency = flight_currency if flight else "USD"

    return {
        "flight": {
            "selected": flight is not None,
            "airline": flight.get("airline_name", flight.get("airline_code", "")) if flight else None,
            "flight_number": flight.get("flight_number", "") if flight else None,
            "origin_iata": flight.get("origin_iata", "") if flight else None,
            "destination_iata": flight.get("destination_iata", "") if flight else None,
            "departure_at": flight.get("departure_at_formatted", "") if flight else None,
            "arrival_at": flight.get("arrival_at_formatted", "") if flight else None,
            "price": flight_cost,
            "currency": flight_currency,
        } if flight else None,
        "hotel": {
            "selected": bool(selected_hotel),
            "name": selected_hotel.get("name", ""),
            "rating": selected_hotel.get("rating", 0),
            "nightly_rate": selected_hotel.get("nightly_rate", 0),
            "total_cost": hotel_cost,
            "currency": currency,
            "place_id": selected_hotel.get("id", ""),
        } if selected_hotel else None,
        "trip_summary": {
            "destination": state.slots.destination_city or "",
            "duration_days": state.slots.duration_days or 0,
            "travelers": state.slots.group_size or 1,
            "origin_city": state.slots.origin_city or "",
        },
        "pricing": {
            "flight_cost": flight_cost,
            "hotel_cost": hotel_cost,
            "total_estimated": round(flight_cost + hotel_cost, 2),
            "currency": currency,
        },
        "trip_id": state.trip_id,
        "has_flight": flight is not None,
        "has_hotel": bool(selected_hotel),
    }

def _build_profile_from_slots(slots: TripSlots, trip_id: str) -> dict:
    from ai_engine.graph.state import TripProfile
    return TripProfile(
        profile_id=None,
        trip_id=trip_id,
        budget_level=slots.budget_level,
        travel_style=slots.travel_style,
        pace=slots.pace,
        interests=slots.interests or [],
        food_preferences=slots.food_preferences or [],
        accommodation_preferences=slots.accommodation_preferences or [],
        preferred_hotel_star_class=slots.preferred_hotel_star_class,
        generated_at=None,
        updated_at=None,
    )

def _available_pool(state: ConversationState) -> list[dict]:
    """Return the richest place pool available for edits."""
    if state.filtered_places:
        return state.filtered_places
    return state.candidate_places or []

def _apply_adjustments_to_slots(state: ConversationState, adjustments: dict) -> dict:
    """Apply preference adjustments to trip slots and return updated preferences."""
    updated = apply_preference_adjustments(state.slots, adjustments)

    if adjustments.get("budget_level"):
        state.slots.budget_level = adjustments["budget_level"]
    if adjustments.get("travel_style"):
        state.slots.travel_style = adjustments["travel_style"]
    if adjustments.get("pace"):
        state.slots.pace = adjustments["pace"]
    if updated.get("interests") is not None:
        state.slots.interests = updated["interests"]
    if updated.get("food_preferences") is not None:
        state.slots.food_preferences = updated["food_preferences"]
    if updated.get("accommodation_preferences") is not None:
        state.slots.accommodation_preferences = updated["accommodation_preferences"]

    return updated
