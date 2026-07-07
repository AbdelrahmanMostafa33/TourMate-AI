"""Flight search and selection conversation flow."""

import logging
import re
from datetime import datetime, timedelta
from typing import Optional

from ai_engine.conversation.conversation_state import ConversationState
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.agents.flight_selection_agent import (
    FlightLocationNotFound,
    FlightSearchUnavailable,
    format_flight_options,
    extract_flight_selection,
)
from ai_engine.conversation.orchestrator_rules import _is_cabin_class_request
from ai_engine.conversation.flows.dependencies import (
    WorkflowDependencies,
    default_workflow_dependencies,
)
from ai_engine.conversation.flows.hotel_flow import _run_hotel_selection_and_present

logger = logging.getLogger(__name__)

def _parse_date_to_iso(date_str: str | None) -> str | None:
    """Parse a user-provided date string to ISO format (YYYY-MM-DD).

    Tries common formats and falls back to None if parsing fails.
    """
    if not date_str:
        return None
    date_str = re.sub(
        r"^(?:on|for)\s+", "", date_str.strip().rstrip(".,"), flags=re.IGNORECASE
    )

    # Already ISO format
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return date_str
    except ValueError:
        pass

    # Try common natural-language formats
    for fmt in (
        "%B %d, %Y", "%b %d, %Y",           # July 28, 2026 / Jul 28, 2026
        "%B %d %Y", "%b %d %Y",              # July 28 2026 / Jul 28 2026
        "%d %B %Y", "%d %b %Y",              # 28 July 2026 / 28 Jul 2026
        "%d/%m/%Y", "%m/%d/%Y",              # 28/07/2026 / 07/28/2026
        "%d-%m-%Y", "%m-%d-%Y",              # 28-07-2026 / 07-28-2026
        "%Y/%m/%d",                           # 2026/07/28
        "%d.%m.%Y",                            # 28.07.2026
    ):
        try:
            parsed = datetime.strptime(date_str, fmt)
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            continue

    # Try ordinal formats (e.g. "second of july", "1st of July", "3rd of July")
    # Remove ordinals and "of" to normalize
    normalized = re.sub(r'(\d+)(st|nd|rd|th)', r'\1', date_str, flags=re.IGNORECASE)
    normalized = re.sub(r'\bof\b', '', normalized, flags=re.IGNORECASE)
    normalized = normalized.strip()

    for fmt in (
        "%B %d %Y", "%b %d %Y",              # July 28 2026 / Jul 28 2026
        "%d %B %Y", "%d %b %Y",              # 28 July 2026 / 28 Jul 2026
    ):
        try:
            parsed = datetime.strptime(normalized, fmt)
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            continue

    # Try dates without a year. Choose the next occurrence, not a date that has passed.
    today = datetime.now().date()
    for value in (date_str, normalized):
        for fmt in ("%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
            for year in range(today.year, today.year + 8):
                try:
                    parsed = datetime.strptime(f"{value} {year}", fmt)
                except ValueError:
                    continue
                if parsed.date() >= today:
                    return parsed.strftime("%Y-%m-%d")

    logger.info("[DateParser] Could not parse date: %r", date_str)
    return None

def _extract_date_range(date_str: str | None) -> tuple[str | None, str | None]:
    """Return departure and optional return parts from a natural date range."""
    if not date_str:
        return None, None
    match = re.match(
        r"^(.+?)\s+(?:to|through|returning|[-\u2013\u2014])\s+(.+)$",
        date_str.strip(),
        re.IGNORECASE,
    )
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return date_str.strip(), None

async def _handle_search_flights(
    state: ConversationState,
    effective_message: str,
    router_result,
    image_features: Optional[VisionFeatures],
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    """Handle the search_flights action — search and present flight options."""
    dependencies = dependencies or default_workflow_dependencies()
    extracted = router_result.extracted
    origin = extracted.get("origin_city") or state.slots.origin_city

    if not origin:
        state.last_question_field = "origin_city"
        message = "Which city would you like to fly from?"
        return {
            "response_type": "chat",
            "message": message,
            "itinerary": state.itinerary,
            "image_features": image_features,
        }

    # Store origin
    state.slots.origin_city = origin
    dest = state.slots.destination_city or ""
    group_size = state.slots.group_size or 1

    # ── Check for cabin class preference ────────────────────────────────
    cabin_class = extracted.get("cabin_class") or state.slots.preferred_cabin_class
    if cabin_class:
        cabin_class = cabin_class.upper().strip()
        valid_classes = {"ECONOMY", "PREMIUM_ECONOMY", "BUSINESS", "FIRST"}
        if cabin_class not in valid_classes:
            mapping = {
                "FIRST CLASS": "FIRST", "FIRST-CLASS": "FIRST", "1ST CLASS": "FIRST",
                "BUSINESS CLASS": "BUSINESS", "BUSINESS-CLASS": "BUSINESS",
                "PREMIUM ECONOMY": "PREMIUM_ECONOMY", "PREMIUM": "PREMIUM_ECONOMY",
                "ECONOMY CLASS": "ECONOMY", "ECONOMY-CLASS": "ECONOMY", "COACH": "ECONOMY",
            }
            cabin_class = mapping.get(cabin_class, None)
        if cabin_class:
            state.slots.preferred_cabin_class = cabin_class

    # ── Auto-set round-trip from trip duration (Option A) ──────────────
    # If the user has a multi-day trip planned, auto-infer round-trip and
    # compute the return date from departure_date + duration_days.
    # No need to ask "one-way or round-trip?" or "what date returning?".
    if state.slots.is_round_trip is None and state.slots.duration_days and state.slots.duration_days >= 1:
        state.slots.is_round_trip = True
        logger.info(
            "[FlightSelection] Auto-set round-trip from duration=%d days",
            state.slots.duration_days,
        )

    # Allow explicit override if the user said "one-way"
    is_round_trip = extracted.get("is_round_trip")
    if is_round_trip is not None:
        state.slots.is_round_trip = is_round_trip
        if is_round_trip is False:
            if state.slots.return_date:
                logger.info(
                    "[FlightSelection] Clearing return date for one-way flight: %s",
                    state.slots.return_date,
                )
            state.slots.return_date = None

    # ── Check for departure date ────────────────────────────────────────
    travel_dates = extracted.get("travel_dates") or state.slots.travel_dates or None
    if not travel_dates:
        state.last_question_field = "travel_dates"
        if state.slots.is_round_trip and state.slots.duration_days:
            message = (
                f"Your {state.slots.duration_days}-day trip means I can set your return flight "
                f"{state.slots.duration_days} days after you leave. What departure date works for you? "
                "If you want to come back on a different day, just tell me that date too."
            )
        else:
            message = f"What date would you like to leave from {origin}?"
        return {
            "response_type": "chat",
            "message": message,
            "itinerary": state.itinerary,
            "image_features": image_features,
        }

    departure_text, range_return_text = _extract_date_range(travel_dates)
    departure_date = _parse_date_to_iso(departure_text)
    if not departure_date:
        state.slots.travel_dates = None
        state.last_question_field = "travel_dates"
        return {
            "response_type": "chat",
            "message": "I couldn't make out that departure date. What future date would you like to leave?",
            "itinerary": state.itinerary,
            "image_features": image_features,
        }

    if datetime.strptime(departure_date, "%Y-%m-%d").date() < datetime.now().date():
        state.slots.travel_dates = None
        state.slots.return_date = None
        state.last_question_field = "travel_dates"
        return {
            "response_type": "chat",
            "message": f"{departure_date} has already passed. What future departure date should I look for?",
            "itinerary": state.itinerary,
            "image_features": image_features,
        }

    return_date = None
    explicit_return_date = extracted.get("return_date") or range_return_text
    if (
        not explicit_return_date
        and not extracted.get("travel_dates")
        and extracted.get("is_round_trip") is None
    ):
        explicit_return_date = state.slots.return_date
    if not state.slots.is_round_trip:
        state.slots.return_date = None
    elif explicit_return_date:
        parsed_return_date = _parse_date_to_iso(explicit_return_date)
        if parsed_return_date and parsed_return_date <= departure_date and not re.search(r"\b\d{4}\b", explicit_return_date):
            departure_year = int(departure_date[:4])
            for year in (departure_year, departure_year + 1):
                candidate = _parse_date_to_iso(f"{explicit_return_date} {year}")
                if candidate and candidate > departure_date:
                    parsed_return_date = candidate
                    break
        if not parsed_return_date:
            state.last_question_field = "return_date"
            return {
                "response_type": "chat",
                "message": "I have your departure date. What date would you like to come back?",
                "itinerary": state.itinerary,
                "image_features": image_features,
            }
        if parsed_return_date <= departure_date:
            state.slots.return_date = None
            state.last_question_field = "return_date"
            return {
                "response_type": "chat",
                "message": "Your return date needs to be after your departure. What later date works for you?",
                "itinerary": state.itinerary,
                "image_features": image_features,
            }
        return_date = parsed_return_date
        state.slots.return_date = return_date
        logger.info("[FlightSelection] Using explicit return date: %s", return_date)
    elif departure_date and state.slots.duration_days:
        try:
            dep = datetime.strptime(departure_date, "%Y-%m-%d")
            ret = dep + timedelta(days=state.slots.duration_days)
            return_date = ret.strftime("%Y-%m-%d")
            state.slots.return_date = return_date
            logger.info(
                "[FlightSelection] Auto-computed return date: %s (depart=%s + %d days)",
                return_date, departure_date, state.slots.duration_days,
            )
        except (ValueError, TypeError):
            logger.warning("[FlightSelection] Could not compute return date from %r", departure_date)

    if state.slots.is_round_trip and state.slots.duration_days:
        if state.last_question_field == "return_date" and not explicit_return_date:
            state.slots.return_date = None
            state.last_question_field = "return_date"
            return {
                "response_type": "chat",
                "message": "What return date would you prefer?",
                "itinerary": state.itinerary,
                "image_features": image_features,
            }
        if (
            not explicit_return_date
            and return_date
            and state.last_question_field != "return_date_confirmation"
        ):
            state.last_question_field = "return_date_confirmation"
            return_day = datetime.strptime(return_date, "%Y-%m-%d").strftime("%B %d, %Y").replace(" 0", " ")
            return {
                "response_type": "chat",
                "message": (
                    f"Based on your {state.slots.duration_days}-day trip, your return would be {return_day}. "
                    "Does that work, or would you like a different return date?"
                ),
                "itinerary": state.itinerary,
                "image_features": image_features,
            }

    trip_type = "round-trip" if state.slots.is_round_trip else "one-way"
    cabin_label = f" ({cabin_class})" if cabin_class else ""
    return_label = f" → return {return_date}" if return_date else ""
    logger.info(
        "[FlightSelection] Searching %s flights: %s → %s (depart=%s%s, adults=%s, cabin=%s)",
        trip_type, origin, dest, departure_date or "(30-day default)", return_label,
        group_size, cabin_class or "any",
    )

    state.slots.flight_search_results = None
    try:
        offers = await dependencies.flight_search(
            origin_city=origin,
            destination_city=dest,
            departure_date=departure_date,
            adults=group_size,
            cabin_class=cabin_class,
            return_date=return_date,
        )
    except FlightLocationNotFound as exc:
        city = str(exc)
        state.last_question_field = exc.field
        if exc.field == "origin_city":
            message = f"I couldn't match {city} to an airport. Which nearby city would you like to fly from?"
        else:
            message = f"I couldn't find an airport near {city}. Which nearby destination city should I search?"
        return {
            "response_type": "chat",
            "message": message,
            "itinerary": state.itinerary,
            "image_features": image_features,
        }
    except FlightSearchUnavailable:
        state.last_question_field = "flight_search"
        return {
            "response_type": "chat",
            "message": "Flight search is having a hiccup right now. Try again in a bit, or we can move on to hotels.",
            "itinerary": state.itinerary,
            "image_features": image_features,
        }
    except Exception:
        logger.exception(
            "[FlightSelection] Unexpected error while searching %s to %s",
            origin,
            dest,
        )
        state.last_question_field = "flight_search"
        return {
            "response_type": "chat",
            "message": "Flight search hit a snag. Want me to try again, or should we move on to hotels?",
            "itinerary": state.itinerary,
            "image_features": image_features,
        }
    state.slots.flight_search_results = offers

    if not offers:
        state.last_question_field = "travel_dates"
        state.slots.travel_dates = None
        state.slots.return_date = None
        message = (
            f"I couldn't find {trip_type} flights from {origin} to {dest} on {departure_date}"
            f"{f' returning {return_date}' if return_date else ''}. "
            "Want to try another date, or shall we move on to hotels?"
        )
    else:
        flight_text = format_flight_options(offers, cabin_class_filter=cabin_class)
        header_note = f" {cabin_class}" if cabin_class else ""
        return_note = f", returning {return_date}" if return_date else ""
        message = (
            f"Here are the available{header_note} {trip_type} flights "
            f"from {origin} to {dest} on {departure_date}{return_note}:\n\n"
            f"{flight_text}\n"
            f"Which one catches your eye? (Just say the number or airline name.)"
        )

    return {
        "response_type": "chat",
        "message": message,
        "itinerary": state.itinerary,
        "image_features": image_features,
        "flight_search_results": offers[:3] if offers else [],
        "trip_type": trip_type,
        "departure_date": departure_date,
        "return_date": return_date,
        "cabin_class": cabin_class,
        "duration_days": state.slots.duration_days,
    }

async def _handle_select_flight(
    state: ConversationState,
    effective_message: str,
    router_result,
    image_features: Optional[VisionFeatures],
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    """Handle the select_flight action — store selection and proceed to hotels.

    If the user instead requests a different cabin class (e.g. "provide first class
    flights"), we intercept it here and re-route to _handle_search_flights with
    the updated cabin class preference — just like _handle_select_hotel intercepts
    accommodation type changes.
    """
    # ── Check for cabin class request first ─────────────────────────
    cabin_class = _is_cabin_class_request(effective_message)
    if cabin_class:
        logger.info(
            "[SelectFlight] Cabin class request '%s' detected — re-routing to search",
            cabin_class,
        )
        # Store the cabin class preference on slots so _handle_search_flights picks it up
        state.slots.preferred_cabin_class = cabin_class
        return await _handle_search_flights(
            state, effective_message, router_result, image_features, dependencies,
        )

    offers = state.slots.flight_search_results or []
    extracted = router_result.extracted
    selected_number = extracted.get("selected_flight_number")

    selected = extract_flight_selection(effective_message, offers, selected_number)

    if not selected:
        # Could not determine which flight
        message = (
            "I didn't catch which flight you want. Please try again with "
            "the number (e.g. 'flight 2') or airline name."
        )
        return {
            "response_type": "chat",
            "message": message,
            "itinerary": state.itinerary,
            "image_features": image_features,
        }

    # Store the selected flight offer in slots
    state.slots.selected_flight_offer = selected

    logger.info(
        "[FlightSelection] User selected flight: %s %s (%s %s)",
        selected.get("airline_name", ""),
        selected.get("flight_number", ""),
        selected.get("total_price", "?"),
        selected.get("currency", ""),
    )

    # DEBUG: Deep inspection of selected offer's raw_offer
    raw_val = selected.get("raw_offer")
    logger.info(
        "[_handle_select_flight] SELECTED offer keys=%s, raw_offer key present=%s, raw_offer value type=%s, raw_offer is None=%s",
        list(selected.keys()),
        "raw_offer" in selected,
        type(raw_val).__name__,
        raw_val is None,
    )
    if raw_val is not None and isinstance(raw_val, dict):
        logger.info(
            "[_handle_select_flight] raw_offer has %d keys: %s",
            len(raw_val),
            list(raw_val.keys())[:20],
        )
        for key in ["id", "type", "source", "instantTicketingRequired"]:
            if key in raw_val:
                logger.info("[_handle_select_flight] raw_offer.%s=%s", key, raw_val[key])

    # Build flight booking info for the Flutter client
    has_raw = selected.get("raw_offer") is not None
    logger.info(
        "[SelectFlight] Building flight_booking - selected=%s %s, "
        "raw_offer present=%s, raw_offer type=%s",
        selected.get("airline_name", ""),
        selected.get("flight_number", ""),
        has_raw,
        type(selected.get("raw_offer")).__name__ if selected.get("raw_offer") else "None",
    )
    flight_booking = {
        "selected_offer": selected,
        "origin_city": state.slots.origin_city,
        "destination_city": state.slots.destination_city,
        "airline": selected.get("airline_name", selected.get("airline_code", "")),
        "flight_number": selected.get("flight_number", ""),
        "total_price": selected.get("total_price", 0),
        "currency": selected.get("currency", ""),
        "raw_offer": selected.get("raw_offer"),
        "trip_id": state.trip_id,
        "is_round_trip": bool(state.slots.is_round_trip),
    }
    if state.slots.return_date:
        flight_booking["return_date"] = state.slots.return_date

    # Present a summary to the user, then proceed to hotel selection
    airline = selected.get("airline_name", selected.get("airline_code", "?"))
    flight_num = selected.get("flight_number", "")
    price = selected.get("total_price", 0)
    currency = selected.get("currency", "")
    origin_iata = selected.get("origin_iata", "")
    dest_iata = selected.get("destination_iata", "")
    depart = selected.get("departure_at_formatted", "")
    arrival = selected.get("arrival_at_formatted", "")

    selection_msg = (
        f"✈️ Great choice! You selected:\n"
        f"**{airline} {flight_num}**: {origin_iata} → {dest_iata}\n"
        f"{depart} → {arrival}\n"
        f"**{price} {currency}**\n\n"
        f"Your flight details are saved. You can book through our payment system.\n"
        f"Now, let's find you a place to stay!"
    )

    # Proceed to hotel selection
    hotel_response = await _run_hotel_selection_and_present(
        state, effective_message, image_features, dependencies=dependencies,
    )

    # Combine the flight selection message with hotel options
    hotel_message = hotel_response.get("message", "")
    combined_message = f"{selection_msg}\n\n{hotel_message}"

    return {
        "response_type": "chat",
        "message": combined_message,
        "itinerary": state.itinerary,
        "image_features": image_features,
        "flight_booking": flight_booking,
        "agent_messages": hotel_response.get("agent_messages", []),
        "accommodation_preferences": hotel_response.get("accommodation_preferences")
            or state.slots.accommodation_preferences or [],
    }
