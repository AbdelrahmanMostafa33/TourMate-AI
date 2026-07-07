"""Conversation request classification and text formatting rules."""

import logging
import re

from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState
from ai_engine.tools.slot_normalizer import _ACCOMMODATION_KEYWORDS

logger = logging.getLogger(__name__)
_HOTEL_NUMBER_EMOJI = ["1\ufe0f\u20e3", "2\ufe0f\u20e3", "3\ufe0f\u20e3", "4\ufe0f\u20e3", "5\ufe0f\u20e3"]

def _build_conversation_context(state) -> str:
    """Build a compact conversation history for the LLM.

    Limited to the last 10 messages to cap token consumption.
    Each message is truncated to 150 characters.
    """
    lines = []
    for msg in (state.history or [])[-10:]:
        role = msg.role.capitalize()
        content = (msg.content or "")[:150]
        lines.append(f"{role}: {content}")
    return "\n".join(lines)

def _apply_accommodation_change(slots, new_type: str, star_class: int | None = None) -> None:
    """Apply accommodation type change with add/remove semantics.

    Adds the new type to existing preferences without removing old ones,
    so preferences accumulate over time rather than being overwritten.
    Also sets preferred_hotel_star_class if provided.
    """
    current = list(slots.accommodation_preferences or [])
    if new_type and new_type not in current:
        current.append(new_type)
    slots.accommodation_preferences = current
    if star_class is not None:
        slots.preferred_hotel_star_class = star_class
    logger.info(
        "[DEBUG_HOTEL_CARD] _apply_accommodation_change: new_type=%s star_class=%s result_prefs=%s",
        new_type, star_class, slots.accommodation_preferences,
    )

def _is_flight_change_request(message: str, extracted: dict) -> dict | None:
    """Detect trip-type/date edits for the existing flight-selection workflow.

    Returns a dict of slot updates to apply, or None if the message does not
    look like a flight edit. Dates are never parsed here; the interpreter owns
    date extraction and passes them through ``extracted``.
    """
    msg_lower = message.lower()
    if not msg_lower:
        return None

    extracted = extracted or {}
    updates: dict = {}

    one_way_patterns = [
        r"\bone[-\s]?way\b",
        r"\bsingle flight\b",
        r"\bsingle ticket\b",
        r"\bno return(?: flight| ticket)?\b",
        r"\bwithout (?:a )?return(?: flight| ticket)?\b",
        r"\bskip (?:the )?return(?: flight)?\b",
        r"\bdo(?:n't| not) need (?:a )?return(?: flight| ticket)?\b",
        r"\bnot (?:a )?round[-\s]?trip\b",
        r"\bjust (?:the )?(?:outbound|departure)(?: flight)?\b",
        r"\bonly (?:the )?(?:outbound|departure)(?: flight)?\b",
    ]
    round_trip_patterns = [
        r"\bround[-\s]?trip\b",
        r"\breturn flight\b",
        r"\breturn ticket\b",
        r"\bboth ways\b",
        r"\bthere and back\b",
        r"\bwith (?:a )?return(?: flight| ticket)?\b",
        r"\badd (?:a )?return(?: flight| ticket)?\b",
        r"\binclude (?:a )?return(?: flight| ticket)?\b",
        r"\bneed (?:a )?return(?: flight| ticket)?\b",
    ]

    one_way_change = any(re.search(pattern, msg_lower) for pattern in one_way_patterns)
    round_trip_change = any(re.search(pattern, msg_lower) for pattern in round_trip_patterns)

    return_date_context = any(kw in msg_lower for kw in (
        "return date",
        "different return",
        "new return",
        "change my return",
        "change the return",
        "push back my return",
        "move my return",
        "returning",
        "come back",
        "coming back",
        "fly back",
        "flight back",
        "back home",
    ))
    departure_date_context = any(kw in msg_lower for kw in (
        "departure date",
        "departing",
        "depart on",
        "leave on",
        "leaving on",
        "fly out",
        "outbound date",
        "travel date",
        "flight date",
    ))
    date_change_context = departure_date_context and any(kw in msg_lower for kw in (
        "actually",
        "change",
        "different",
        "instead",
        "move",
        "new",
        "push",
        "switch",
        "update",
    ))

    if one_way_change:
        updates["is_round_trip"] = False
    elif round_trip_change:
        updates["is_round_trip"] = True

    if not one_way_change:
        extracted_round_trip = extracted.get("is_round_trip")
        if extracted_round_trip is not None and (round_trip_change or return_date_context):
            updates["is_round_trip"] = extracted_round_trip

        return_date = extracted.get("return_date")
        if return_date and (return_date_context or round_trip_change):
            updates["is_round_trip"] = True
            updates["return_date"] = return_date

    travel_dates = extracted.get("travel_dates")
    if travel_dates and date_change_context:
        updates["travel_dates"] = travel_dates

    if not updates:
        return None

    logger.info(
        "[FlightChangeRequest] Detected flight change updates=%s in '%s'",
        updates, message[:60],
    )
    return updates

def _apply_flight_change_updates(state: ConversationState, updates: dict) -> None:
    """Apply flight edit slot updates and clear stale round-trip state."""
    travel_dates = updates.get("travel_dates")
    if travel_dates:
        state.slots.travel_dates = travel_dates

    if updates.get("is_round_trip") is False:
        state.slots.is_round_trip = False
        if state.slots.return_date:
            logger.info(
                "[FlightChangeRequest] Clearing return date for one-way flight: %s",
                state.slots.return_date,
            )
        state.slots.return_date = None
        return

    if "is_round_trip" in updates:
        state.slots.is_round_trip = updates["is_round_trip"]

    return_date = updates.get("return_date")
    if return_date:
        state.slots.return_date = return_date
        state.slots.is_round_trip = True

def _flight_change_acknowledgment(updates: dict) -> str:
    """Build a short acknowledgement to prefix the refreshed flight search."""
    if updates.get("is_round_trip") is False:
        return "Got it - switching to one-way."
    if updates.get("return_date"):
        return f"Got it - updating the return date to {updates['return_date']}."
    if updates.get("is_round_trip") is True:
        return "Got it - switching to round-trip."
    if updates.get("travel_dates"):
        return "Got it - updating the flight date."
    return "Got it - updating the flight search."

def _is_cabin_class_request(modification_request: str) -> str | None:
    """Detect if the user is asking for a specific cabin class during flight selection.

    Returns the normalized cabin class (e.g. 'FIRST', 'BUSINESS', 'PREMIUM_ECONOMY',
    'ECONOMY') if a cabin class request is detected, or None otherwise.

    This intercepts phrases like "first class flights", "business class",
    "premium economy", etc. during FLIGHT_SELECTION, so they aren't misrouted
    as selecting the first flight option (number 1).
    """
    msg_lower = modification_request.lower()

    # Check for explicit cabin class keywords with context words.
    # These patterns indicate the user wants a *type* of flight, not a flight number.
    # The presence of "class", "flights", "tickets", "seats", or "cabin" alongside
    # a class keyword strongly suggests a cabin class request.
    has_travel_context = any(kw in msg_lower for kw in (
        "class", "flights", "flight", "tickets", "seats", "cabin",
        "premium", "business", "economy", "coach", "first",
        "provide", "show", "give me", "i want", "change to",
        "let it be", "make it", "switch to",
        "upgrade", "downgrade",
    ))

    if not has_travel_context:
        return None

    # Detect specific cabin class phrases (longest-first to avoid short-circuit).
    # Only explicit compound phrases are matched — bare keywords like "first"
    # are NOT included to avoid false positives on selection phrases like
    # "I want the first one" (which means flight #1, not FIRST class).
    cabin_patterns = [
        # Longest compound phrases first (checked before shorter substrings)
        ("premium economy", "PREMIUM_ECONOMY"),
        ("premium-economy", "PREMIUM_ECONOMY"),
        ("first class", "FIRST"),
        ("first-class", "FIRST"),
        ("1st class", "FIRST"),
        ("business class", "BUSINESS"),
        ("business-class", "BUSINESS"),
        ("economy class", "ECONOMY"),
        ("economy-class", "ECONOMY"),
        # Common phrasings without the word "class" (e.g. "economy flights")
        ("economy flights", "ECONOMY"),
        ("economy tickets", "ECONOMY"),
        ("economy seats", "ECONOMY"),
        ("business flights", "BUSINESS"),
        ("business tickets", "BUSINESS"),
        ("coach flights", "ECONOMY"),
        ("coach tickets", "ECONOMY"),
        ("coach seats", "ECONOMY"),
    ]

    for keyword, cabin_type in cabin_patterns:
        if keyword in msg_lower:
            logger.info(
                "[CabinClassRequest] Detected cabin class: %s in '%s'",
                cabin_type, modification_request[:60],
            )
            return cabin_type

    return None

def _might_need_preference_update(classification: dict) -> bool:
    """Check if the edit classification could potentially need preference adjustment.

    REGENERATE edits go straight to the full pipeline, so preference
    adjustment is never needed.  All other edit types (preference_edit,
    surgical, unknown) may benefit from having adjustments pre-computed.
    """
    edit_type = (classification.get("edit_type") or "").upper()
    return edit_type != "REGENERATE"

def _is_star_class_request(modification_request: str) -> int | None:
    """Detect if the user is asking for a specific hotel star class.

    Returns the star class (1-5) if detected, or None otherwise.
    This intercepts phrases like "4-star hotels", "5 star", "four star", etc.
    during hotelling, without triggering a false accommodation type change.

    Modeled after _is_cabin_class_request for flight cabin class detection.
    """
    msg_lower = modification_request.lower()

    # Check for digit-star patterns: "4-star", "5 star", "3-star", etc.
    star_match = re.search(r'(\d+)\s*-?\s*star', msg_lower)
    if star_match:
        try:
            star_class = int(star_match.group(1))
            if 1 <= star_class <= 5:
                logger.info(
                    "[StarClassRequest] Detected star class: %d-star in '%s'",
                    star_class, modification_request[:60],
                )
                return star_class
        except (ValueError, TypeError):
            pass

    # Check for word patterns: "four star", "five star", "three star"
    word_patterns = {
        "four star": 4, "five star": 5, "three star": 3,
        "four-star": 4, "five-star": 5, "three-star": 3,
    }
    for phrase, star_class in word_patterns.items():
        if phrase in msg_lower:
            logger.info(
                "[StarClassRequest] Detected star class: %d-star (word) in '%s'",
                star_class, modification_request[:60],
            )
            return star_class

    return None


def _is_accommodation_type_change(modification_request: str, current_preferences: list[str] | None = None) -> tuple[str | None, int | None]:
    """Detect if the user is asking to change accommodation type (e.g. 'resorts instead of hotels').

    Returns a tuple of (accommodation_type, star_class).
    accommodation_type is a canonical type string (e.g. 'resort', 'hostel', 'luxury', 'hotel')
    or None if no type change is detected.
    star_class is an int (1-5) if a star class change is detected, or None otherwise.
    """
    msg_lower = modification_request.lower()

    # Patterns that indicate an accommodation type change:
    # "provide resorts instead of hotels"
    # "switch to resorts"
    # "change to luxury hotels"
    # "use hostels instead"
    # "replace with resorts"
    # "resorts instead"
    # "i want resorts"
    # "give me resorts"

    # Use the standalone _is_star_class_request for star class detection
    star_class = _is_star_class_request(modification_request)

    # Check for "instead of" / "instead" patterns
    has_instead = "instead" in msg_lower
    has_switch = any(kw in msg_lower for kw in ("switch to", "change to", "replace with", "use "))
    has_want = any(kw in msg_lower for kw in (
        "i want ", "give me ", "provide ", "show me ",
        "let it be ", "i'd like ", "i would like ",
        "prefer ", "make it ",
    ))

    # Also treat bare star class mentions as changes (e.g. "4-star hotels" with no switch keyword)
    if star_class is not None:
        has_want = True  # A star class mention implies intent

    if not (has_instead or has_switch or has_want):
        return None, None

    # Extract the accommodation type keyword mentioned
    # Use word-boundary matching and break on FIRST match since
    # _ACCOMMODATION_KEYWORDS lists specific phrases first.
    # This ensures "boutique hotel" -> luxury (not overwritten by "hotel").
    matched_type = None
    for keyword, acc_type in _ACCOMMODATION_KEYWORDS:
        if keyword in msg_lower:
            matched_type = acc_type
            break

    # Skip no-op type matches
    # If the matched accommodation type is already in the user's current
    # preferences, don't treat it as a change.  This prevents false positives
    # like "4-star hotels" triggering a "hotel" type change when the user
    # already prefers hotels.
    if matched_type and current_preferences:
        if matched_type in current_preferences:
            logger.info(
                "[AccommodationTypeChange] Skipping no-op type '%s' "
                "(already in current preferences: %s)",
                matched_type, current_preferences,
            )
            matched_type = None

    if matched_type:
        logger.info(
            "[AccommodationTypeChange] Detected accommodation type change: %s in '%s'",
            matched_type, modification_request[:60],
        )
    return matched_type, star_class

def _format_hotel_options(itinerary: dict) -> str:
    """Format hotel suggestions as numbered options for user selection."""
    hotels = itinerary.get("accommodation_suggestions", [])
    if not hotels:
        return "No hotel options available."

    lines = []
    for i, hotel in enumerate(hotels):
        num_emoji = _HOTEL_NUMBER_EMOJI[i] if i < len(_HOTEL_NUMBER_EMOJI) else f"{i + 1}."
        name = hotel.get("name", "Unknown")
        rating = hotel.get("rating", 0)
        acc_type = hotel.get("accommodation_type", "")
        sub_cat = hotel.get("sub_category", "")
        amenities = hotel.get("amenities", [])
        address = hotel.get("address", "")
        maps_link = hotel.get("maps_link", "")
        why = hotel.get("why_recommended", "")

        type_label = sub_cat.title() if sub_cat else (acc_type.capitalize() if acc_type else "Hotel")
        star_count = min(round(rating or 0), 5)
        stars_str = "⭐" * star_count

        lines.append(f"{num_emoji} **{name}** ({type_label})")
        if rating:
            lines.append(f"   {stars_str} {rating}/5")
        if amenities:
            am_str = ", ".join(a.capitalize() for a in amenities[:6])
            if len(amenities) > 6:
                am_str += f" +{len(amenities) - 6} more"
            lines.append(f"   🏷 {am_str}")
        if address:
            lines.append(f"   📍 {address[:70]}")
        if maps_link:
            lines.append(f"   🗺 {maps_link[:80]}")
        if why:
            lines.append(f"   💡 {why[:150]}")
        lines.append("")

    return "\n".join(lines)

def _format_itinerary(itinerary: dict, approved: bool = False) -> str:
    if not itinerary:
        return "I wasn't able to generate a complete itinerary. Please try again."

    lines = []
    destination = itinerary.get("destination", "your destination")
    days = itinerary.get("days", [])
    hotels = itinerary.get("accommodation_suggestions", [])
    selected_hotel = itinerary.get("selected_hotel")

    if approved:
        lines.append(f"✅ Your trip to {destination} has been approved!")
        lines.append("")
        if selected_hotel:
            lines.append(f"🏨 Chosen Hotel: {selected_hotel.get('name', 'Selected')}")
            lines.append("")
    else:
        lines.append(f"✨ Here's your personalized {len(days)}-day itinerary for {destination}!")
        lines.append("")

    # Always show the day-by-day stops
    for day in days:
        day_num = day.get("day_number", "?")
        theme = day.get("theme", "")
        stops = day.get("stops", [])

        header = f"🗓 Day {day_num}"
        if theme:
            header += f" — {theme}"
        lines.append(header)

        for idx, stop in enumerate(stops, 1):
            name = stop.get("name", "Unknown")
            time_slot = stop.get("suggested_time_of_day", "")
            duration = stop.get("estimated_duration_minutes", 0)
            why = stop.get("why_recommended", "")
            rating = stop.get("rating")
            cat = stop.get("category", "")
            sub_cat = stop.get("sub_category", "")

            cuisine = stop.get("cuisine_type", "")
            address = stop.get("address", "")
            maps_link = stop.get("maps_link", "")
            review_count = stop.get("review_count")
            price_level = stop.get("price_level")
            entry_fee = stop.get("entry_fee")
            hours = stop.get("hours") or stop.get("opening_hours", {})

            time_emoji = {"morning": "🌅", "afternoon": "☀️", "evening": "🌙"}.get(time_slot, "📍")
            time_label = time_slot.capitalize() if time_slot else ""

            parts = [f"  {time_emoji} {name}"]
            if time_label:
                parts.append(f"({time_label})")
            if duration:
                parts.append(f"{duration} min")
            lines.append(" • ".join(parts))

            detail_bits = []
            # Show sub_category first (more specific than category)
            label = sub_cat.title() if sub_cat else (cat.title() if cat else "")
            if label:
                detail_bits.append(label)
            if rating:
                rating_str = f"⭐ {rating}"
                if review_count:
                    rating_str += f" ({review_count:,} reviews)"
                detail_bits.append(rating_str)
            elif review_count:
                detail_bits.append(f"({review_count:,} reviews)")
            # Show cuisine type for restaurants
            if cuisine and cat == "restaurant":
                detail_bits.append(f"🍲 {cuisine}")

            if price_level:
                detail_bits.append(f"💰 {price_level}")
            if entry_fee:
                detail_bits.append(f"🎟 {entry_fee}")
            if detail_bits:
                sep = " · "
                lines.append(f"      {sep.join(detail_bits)}")

            # Extra details on their own lines
            if hours and isinstance(hours, dict):
                first_hour = next(iter(hours.values()), "")
                if first_hour:
                    lines.append(f"      🕐 {first_hour[:60]}")
            elif hours and isinstance(hours, str):
                lines.append(f"      🕐 {hours[:60]}")
            if address:
                lines.append(f"      📍 {address[:80]}")
            if maps_link:
                short_link = maps_link[:80] + "..." if len(maps_link) > 80 else maps_link
                lines.append(f"      🗺 {short_link}")
            if why:
                lines.append(f"      💡 {why}")

        lines.append("")        # Hotels section
    if hotels:
        lines.append("🏨 Where to Stay")
        for hotel in hotels:
            name = hotel.get("name", "Unknown")
            acc_type = hotel.get("accommodation_type", "")
            sub_cat = hotel.get("sub_category", "")
            rating = hotel.get("rating", 0)
            amenities = hotel.get("amenities", [])
            address = hotel.get("address", "")
            maps_link = hotel.get("maps_link", "")
            why = hotel.get("why_recommended", "")
            review_count = hotel.get("review_count")
            is_selected = selected_hotel and hotel.get("id") == selected_hotel.get("id")

            type_label = sub_cat.title() if sub_cat else (acc_type.capitalize() if acc_type else "")
            star_count = min(round(rating or 0), 5)
            stars_str = "⭐" * star_count if star_count > 0 else ""

            # Mark selected hotel with a checkmark
            prefix = "  ✅ " if is_selected else "  • "
            line = f"{prefix}{name}"
            if type_label:
                line += f" ({type_label})"
            if rating:
                line += f" {stars_str} {rating}"
            if review_count:
                line += f" ({review_count:,} reviews)"
            lines.append(line)

            if amenities:
                am_str = ", ".join(a.capitalize() for a in amenities[:6])
                if len(amenities) > 6:
                    am_str += f" +{len(amenities) - 6} more"
                lines.append(f"      🏷 {am_str}")
            if address:
                lines.append(f"      📍 {address[:60]}")
            if maps_link:
                short_link = maps_link[:70] + "..." if len(maps_link) > 70 else maps_link
                lines.append(f"      🗺 {short_link}")
            if why:
                lines.append(f"      💡 {why}")

    lines.append("")
    if not approved:
        lines.append("💡 You can ask me to modify any part of this itinerary, or say 'approve' to save it!")
    return "\n".join(lines)
