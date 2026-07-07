"""
Message Interpreter — Single context-aware LLM call with structured output.

Replaces the 3-call pattern (intent parser + clarification + general chat)
with 1 intelligent call that sees full conversation history.

Uses Pydantic models + .with_structured_output() to guarantee valid JSON
from the LLM, eliminating manual JSON parsing and markdown fence stripping.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, Any, List, Optional, Literal, Union, Annotated

from pydantic import BaseModel, Field, BeforeValidator
from langchain_core.messages import BaseMessage, SystemMessage, HumanMessage, AIMessage

from ai_engine.llm import invoke_with_fallback
from ai_engine.conversation.conversation_state import (
    ConversationState,
    ConversationPhase,
)
from ai_engine.tools.slot_normalizer import normalize_extracted_slots
from ai_engine.observability import traced

logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _coerce_int(value) -> int | None:
    """Coerce a value to int if possible; return None for null/missing."""
    if value is None:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _coerce_list(value) -> list[str] | None:
    """Coerce a value to a list of strings.

    Handles the common LLM bug where ``Optional[List[str]]`` fields are
    returned as a JSON-encoded string (e.g. ``'["history"]'``) instead of
    a native list (``["history"]``).
    """
    if value is None:
        return None
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    if isinstance(value, str):
        value = value.strip()
        # Try parsing as JSON array (most common LLM bug)
        if value.startswith("[") and value.endswith("]"):
            try:
                import json
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    return [str(item) for item in parsed if item is not None]
            except json.JSONDecodeError:
                pass
        # Treat bare string as single-element list
        return [value]
    return None


# ── Structured Output Schema (Pydantic) ──────────────────────────────────────

class ExtractedSlots(BaseModel):
    """Travel information extracted from the user's message."""

    destination_city: Optional[str] = Field(
        default=None,
        description=(
            "REQUIRED: City name ONLY. The system ONLY supports specific cities. "
            "NEVER accept a country name (e.g. 'Egypt', 'France', 'USA') as a city. "
            "Valid examples: 'Cairo', 'Luxor', 'Aswan', 'Paris'. "
            "If the user gives a country name, set this to null and ask for a specific city."
        ),
    )
    destination_country: Optional[str] = Field(
        default=None,
        description="Country name — fill this only if the user explicitly mentions a country",
    )
    duration_days: Optional[str] = Field(
        default=None,
        description="Number of days for the trip (e.g. 3)",
    )
    travel_dates: Optional[str] = Field(
        default=None,
        description="Specific dates or time range if mentioned",
    )
    group_size: Optional[str] = Field(
        default=None,
        description="Number of travelers (e.g. 2)",
    )
    traveler_group_type: Optional[str] = Field(
        default=None,
        description="Traveler group type: 'solo', 'couple', 'family', 'friends', or 'business'",
    )
    special_requests: Optional[Annotated[List[str], BeforeValidator(_coerce_list)]] = Field(
        default=None,
        description="Any special requirements or requests (e.g. ['add Grand Egyptian Museum'])",
    )
    budget_level: Optional[str] = Field(
        default=None,
        description="Budget level: 'budget', 'moderate', or 'luxury'",
    )

    preferred_hotel_star_class: Optional[str] = Field(
        default=None,
        description=(
            "Preferred hotel star rating, e.g. '4-star', '5 star', 'four star'. "
            "Extract as a simple string like '4' or '5'."
        ),
    )

    travel_style: Optional[str] = Field(
        default=None,
        description="Travel style: 'romantic', 'adventure', 'family', 'solo', 'cultural', or 'relaxation'",
    )
    pace: Optional[str] = Field(
        default=None,
        description="Pace: 'relaxed', 'moderate', or 'packed'",
    )
    interests: Optional[Annotated[List[str], BeforeValidator(_coerce_list)]] = Field(
        default=None,
        description="List of interests (e.g. ['history', 'food', 'architecture'])",
    )
    food_preferences: Optional[Annotated[List[str], BeforeValidator(_coerce_list)]] = Field(
        default=None,
        description="Food preferences (e.g. ['local cuisine', 'vegetarian'])",
    )
    accommodation_preferences: Optional[Annotated[List[str], BeforeValidator(_coerce_list)]] = Field(
        default=None,
        description=(
            "Accommodation preferences using natural language that maps to accommodation types. "
            "Use terms containing one of these keywords: 'hotel' (standard), 'hostel' (budget/shared), "
            "'resort' (all-inclusive/beach), 'luxury'/'boutique'/'palace' (high-end). "
            "Examples: ['boutique hotel'], ['hostel'], ['beach resort'], ['luxury hotel']"
        ),
    )
    preferred_hotel_star_class: Optional[str] = Field(
        default=None,
        description=(
            "The hotel star class the user wants (1-5). "
            "Extract when the user mentions a star rating like '4-star', '5-star', "
            "'3 stars', 'four star', etc. "
            "Valid values: '1', '2', '3', '4', '5'. "
            "Only used for accommodation/hotel selection. "
            "Examples: 'provide 4-star hotels' → '4', '5 star hotel' → '5'."
        ),
    )
    selected_hotel_name: Optional[str] = Field(
        default=None,
        description=(
            "When the user picks a specific hotel during hotel_selection phase, "
            "extract the hotel name or number they referenced (e.g. 'Marriott', "
            "'the first one', 'hotel 2'). Only used for select_hotel action."
        ),
    )
    selected_hotel_number: Optional[Annotated[Union[int, str], BeforeValidator(_coerce_int)]] = Field(
        default=None,
        description=(
            "The 1-based index of the hotel the user chose, if they specified "
            "by number (e.g. 'hotel 2' → 2). Only used for select_hotel action."
        ),
    )

    # ── Flight Related ──────────────────────────────────────────────
    origin_city: Optional[str] = Field(
        default=None,
        description=(
            "The city the user will fly FROM (origin). "
            "Only used during FLIGHT_SELECTION phase (e.g. 'Cairo', 'London')."
        ),
    )
    selected_flight_number: Optional[Annotated[Union[int, str], BeforeValidator(_coerce_int)]] = Field(
        default=None,
        description=(
            "The 1-based index of the flight the user chose from the search results. "
            "Only used for select_flight action (e.g. 'the first one' → 1, 'flight 2' → 2)."
        ),
    )
    cabin_class: Optional[str] = Field(
        default=None,
        description=(
            "The cabin class the user wants for flights. "
            "Only used during FLIGHT_SELECTION phase. "
            "Valid values: 'ECONOMY', 'PREMIUM_ECONOMY', 'BUSINESS', 'FIRST'. "
            "Extract when user says things like 'first class', 'business class', 'economy'."
        ),
    )
    is_round_trip: Optional[bool] = Field(
        default=None,
        description=(
            "Whether the user wants a round-trip (both departure and return). "
            "Only used during FLIGHT_SELECTION phase. "
            "Set to true if user says 'round trip', 'return', 'both ways'. "
            "Set to false if user says 'one-way', 'one way'. Leave null if not specified."
        ),
    )
    return_date: Optional[str] = Field(
        default=None,
        description=(
            "The return date for a round-trip flight (ISO format or natural language). "
            "Only used during FLIGHT_SELECTION phase when is_round_trip is true. "
            "Extract when user says 'returning on July 30', 'come back August 1'."
        ),
    )


class InterpreterOutput(BaseModel):
    """Structured output from the message interpreter."""

    action: Literal["plan_trip", "ask_clarification", "answer_question", "approve_itinerary", "modify_itinerary", "select_hotel", "search_flights", "select_flight"] = Field(
        description=(
            "What to do next. One of: "
            "'plan_trip' (all info collected), "
            "'ask_clarification' (need more info), "
            "'answer_question' (user asked a question), "
            "'approve_itinerary' (user approved), "
            "'modify_itinerary' (user wants changes), "
            "'select_hotel' (user is choosing a hotel from options presented), "
            "'search_flights' (user wants to search/see flights during FLIGHT_SELECTION phase), "
            "'select_flight' (user picked a specific flight from the options)"
        )
    )
    extracted: ExtractedSlots = Field(
        default_factory=ExtractedSlots,
        description="Any travel information extracted from the user's message",
    )
    response: str = Field(
        description="Your natural conversational response to the user"
    )


# ── InterpretationResult (return type, uses dicts for flexibility) ───────────

class InterpretationResult:
    """Final output from interpret_message — uses plain dicts for extracted slots."""

    __slots__ = ("action", "extracted", "response")

    def __init__(self, action: str, extracted: Dict[str, Any], response: str):
        self.action = action
        self.extracted = extracted
        self.response = response


# ── Interpreter Prompt ──────────────────────────────────────────────────────

INTERPRETER_SYSTEM_PROMPT = """You are TourMate AI, a travel planning assistant having a conversation with a user.

## Current State
- Phase: {phase}
- City: {destination}
- Home city for flights: {home_city}
- Duration: {duration}
- Budget: {budget}
- Style: {style}
- Pace: {pace}
- Interests: {interests}
- Food: {food}
- Accommodation: {accommodation}
- Travel dates: {travel_dates}
- Group size: {group_size}
- Traveler group type: {traveler_group_type}
- Still missing: {missing_fields}
- Last question asked about: {last_question_field}
{itinerary_context}

## IMPORTANT: Disambiguation
The 'Last question asked about' field tells you which slot you were asking about in your previous response.
If the user gives a short single-word answer, they are almost certainly answering THAT specific question -
extract it into the corresponding field, NOT into other fields.

Examples:
- If last question was 'pace' and user says 'mixed' → pace: 'mixed', NOT food_preferences
- If last question was 'budget_level' and user says 'high' → budget_level: 'high', NOT interests
- If last question was 'interests' and user says 'nature' → interests: ['nature'], NOT pace

## Action Priority (highest to lowest - pick the FIRST that matches)

1. **(HIGHEST) modify_itinerary** - If phase is "itinerary_review" and the user asks to add, remove, change, swap, update, or modify ANYTHING in their itinerary, ALWAYS use this action. This takes priority over every other rule, including plan_trip.

2. **approve_itinerary** - If the user approves, confirms, or says the itinerary looks good. ALSO used during hotel_selection phase when the user says "looks good", "approve", or "they all look good" to accept the default (first) hotel. ALSO used during flight_selection phase when the user says "skip flights", "no flights", "go to hotels", "I don't need flights", or simply "approve".

3. **select_hotel** - ONLY during hotel_selection phase. If the user picks a specific hotel (by number like "hotel 2" or by name like "the Marriott"), use this action. Extract the hotel name or number into selected_hotel_name / selected_hotel_number.

4. **search_flights** - ONLY during flight_selection phase. If the user provides an origin city (e.g. "from Cairo") or wants to see/search flights, use this action. Extract the origin_city if mentioned.

5. **select_flight** - ONLY during flight_selection phase. If the user picks a specific flight by number (e.g. "flight 2", "the first one", "option 3"), use this action. Extract selected_flight_number (1-based).

6. **plan_trip** - Only when ALL required info (city + duration + interests) is collected. If there's already an itinerary shown in the Current State above, do NOT use this - use modify_itinerary instead.

7. **(LOWEST) ask_clarification** - When more information is needed.

## General Instructions
1. Extract any travel information from the user's message into the "extracted" field
2. NEVER ask for information they already provided - check the Current State above
3. Respond like a friendly travel buddy. Acknowledge naturally without stock openers such as "Got it". Never use an em dash character.
4. If the city or duration is missing, ask for ONE thing at a time - start with the city, then duration.
   Ask for a SPECIFIC city name (e.g. "Cairo", "Luxor").
   CRITICAL: The system has data ONLY for cities, NOT for countries.
   - If the user says "Egypt", "France", or any country → do NOT set destination_city.
     Instead, reply: "Which city in that country?" and leave destination_city as null.
   - If the user says "Cairo" → set destination_city = "Cairo" and proceed.
   - If the user says a city name in another country → that's fine as long as it's a city.

5. **Interest question**: After the city + duration are both set, ask about their interests.
   Tell them they can:
   - Type their interests (e.g. "history, food, art")
   - Upload a photo showing what they like (the system will analyse it)
   - Say "no preference" / "surprise me" to skip (interests will be left empty)
   If interests are already provided (from a previous turn or from an image), do NOT ask again.

6. NEVER ask about budget, pace, style, food, accommodation, traveler count, dates, or traveler group - those are all handled by smart defaults.
7. Be warm and concise. Use natural, everyday wording and short sentences.
   Do not use em dashes. Use commas, periods, or parentheses instead.
8. Respond in the same language the user writes in
9. NEVER confirm or ask "Is that correct?" - if the user provides a clear answer, accept it immediately.
"""


# ── Context Building ─────────────────────────────────────────────────────────

def _build_itinerary_summary(state: ConversationState) -> str:
    if not state.itinerary:
        return ""

    days = state.itinerary.get("days", [])
    lines = [f"\n## Current Itinerary: {len(days)} days planned"]

    for day in days:
        day_num = day.get("day_number", "?")
        theme = day.get("theme", "")
        stops = day.get("stops", [])
        stop_names = [s.get("name", "?") for s in stops[:4]]
        lines.append(f"Day {day_num}: {theme} — {', '.join(stop_names)}")

    # In HOTEL_SELECTION phase, show hotels with numbers so the user can pick
    hotels = state.itinerary.get("accommodation_suggestions", [])
    if hotels and state.phase == ConversationPhase.HOTEL_SELECTION:
        lines.append("\n## Available Hotels (choose one):")
        for i, h in enumerate(hotels, 1):
            name = h.get("name", "?")
            rating = h.get("rating", 0)
            acc_type = h.get("accommodation_type", "")
            lines.append(f"  {i}. {name} ({acc_type}, rating={rating})")
        lines.append("\nThe user must pick a hotel (by number or name). If they say 'looks good' or 'approve', select the first hotel (number 1).")
    elif hotels:
        hotel_names = [h.get("name", "?") for h in hotels[:3]]
        lines.append(f"Hotels: {', '.join(hotel_names)}")

    # In FLIGHT_SELECTION phase, show flight search results if available
    if state.phase == ConversationPhase.FLIGHT_SELECTION:
        slots = state.slots
        if slots.flight_search_results and not slots.selected_flight_offer:
            lines.append("\n## Available Flights (choose one):")
            for i, f in enumerate(slots.flight_search_results[:5], 1):
                airline = f.get("airline_name", f.get("airline_code", "?"))
                flight_num = f.get("flight_number", "?")
                depart = f.get("departure_at_formatted", "")
                arrival = f.get("arrival_at_formatted", "")
                price = f.get("total_price", "?")
                currency = f.get("currency", "")
                origin = f.get("origin_iata", "")
                dest = f.get("destination_iata", "")
                lines.append(f"  {i}. {airline} {flight_num}: {origin}→{dest}, {depart}→{arrival}, {price} {currency}")
            lines.append("\nThe user can pick a flight by number (e.g. 'flight 2') or name (e.g. 'the Emirates one').")
        elif not slots.origin_city:
            lines.append("\nAsk the user where they will be flying FROM (origin city).")
        elif not slots.flight_search_results:
            lines.append("\nAsk the user if they want to search for flights for this trip.")
        else:
            lines.append("\nA flight has been selected. Ask if the user wants to proceed, or if they'd like to see different options.")

    return "\n".join(lines)


# ── Action Normalization ─────────────────────────────────────────────────────

_ACTION_ALIASES = {
    "plan_trip": "plan_trip",
    "generate_plan": "plan_trip",
    "generate_itinerary": "plan_trip",
    "start_planning": "plan_trip",
    "ask_clarification": "ask_clarification",
    "ask_question": "ask_clarification",
    "clarify": "ask_clarification",
    "answer_question": "answer_question",
    "answer": "answer_question",
    "general_chat": "answer_question",
    "approve_itinerary": "approve_itinerary",
    "approve": "approve_itinerary",
    "confirm": "approve_itinerary",
    "select_hotel": "select_hotel",
    "hotel_selection": "select_hotel",
    "pick_hotel": "select_hotel",
    "choose_hotel": "select_hotel",
    "modify_itinerary": "modify_itinerary",
    "modify": "modify_itinerary",
    "change": "modify_itinerary",
    "update": "modify_itinerary",
    "search_flights": "search_flights",
    "search_flight": "search_flights",
    "show_flights": "search_flights",
    "find_flights": "search_flights",
    "look_for_flights": "search_flights",
    "select_flight": "select_flight",
    "pick_flight": "select_flight",
    "choose_flight": "select_flight",
    "book_flight": "select_flight",
    "take_flight": "select_flight",
}


def _normalize_action(action: str) -> str:
    return _ACTION_ALIASES.get(action.lower().strip(), "answer_question")


def _build_extracted_dict(extracted: ExtractedSlots) -> dict:
    raw = extracted.model_dump()
    raw["duration_days"] = _coerce_int(raw.get("duration_days"))
    raw["group_size"] = _coerce_int(raw.get("group_size"))
    raw["selected_flight_number"] = _coerce_int(raw.get("selected_flight_number"))
    raw = {k: v for k, v in raw.items() if v is not None}
    # Keep select_hotel fields even if they are the only extracted fields
    normalized = normalize_extracted_slots(raw)
    if extracted.preferred_hotel_star_class is not None:
        try:
            star = int(extracted.preferred_hotel_star_class)
            if 1 <= star <= 5:
                normalized["preferred_hotel_star_class"] = star
        except (ValueError, TypeError):
            pass
    if extracted.selected_hotel_name:
        normalized["selected_hotel_name"] = extracted.selected_hotel_name
    if extracted.selected_hotel_number is not None:
        normalized["selected_hotel_number"] = extracted.selected_hotel_number
    # Flight fields
    if extracted.origin_city:
        normalized["origin_city"] = extracted.origin_city
    if extracted.selected_flight_number is not None:
        normalized["selected_flight_number"] = extracted.selected_flight_number
    if extracted.cabin_class:
        normalized["cabin_class"] = extracted.cabin_class
    if extracted.is_round_trip is not None:
        normalized["is_round_trip"] = extracted.is_round_trip
    if extracted.return_date:
        normalized["return_date"] = extracted.return_date
    return normalized


# ── Main Interpreter Function ───────────────────────────────────────────────

def _contains_calendar_date(text: str) -> bool:
    months = (
        "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        "jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
    )
    pattern = (
        rf"\b(?:\d{{4}}-\d{{1,2}}-\d{{1,2}}|"
        rf"\d{{1,2}}[/-]\d{{1,2}}(?:[/-]\d{{2,4}})?|"
        rf"(?:{months})\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?|"
        rf"\d{{1,2}}\s+(?:{months})(?:\s+\d{{4}})?)\b"
    )
    return bool(re.search(pattern, text, re.IGNORECASE))


@traced(name="message_interpreter", tags=["conversation", "interpreter"], metadata={"component": "message_interpreter"})
async def interpret_message(state: ConversationState, user_message: str) -> InterpretationResult:
    """Single context-aware LLM call with structured output."""
    slots = state.slots
    missing = slots.missing_required()
    missing_str = ", ".join(missing) if missing else "none — all info collected!"

    itinerary_context = ""
    if state.phase in (ConversationPhase.ITINERARY_REVIEW, ConversationPhase.FLIGHT_SELECTION, ConversationPhase.HOTEL_SELECTION):
        itinerary_context = _build_itinerary_summary(state)

    system_prompt = INTERPRETER_SYSTEM_PROMPT.format(
        phase=state.phase.value,
        destination=slots.destination_city or "not yet provided",
        home_city=slots.origin_city or "not provided",
        duration=f"{slots.duration_days} days" if slots.duration_days else "not yet provided",
        budget=slots.budget_level or "not yet provided",
        style=slots.travel_style or "not yet provided",
        pace=slots.pace or "not yet provided",
        interests=", ".join(slots.interests) if slots.interests else "not yet provided",
        food=", ".join(slots.food_preferences) if slots.food_preferences else "not yet provided",
        accommodation=", ".join(slots.accommodation_preferences) if slots.accommodation_preferences else "not yet provided",
        travel_dates=slots.travel_dates or "not yet provided",
        group_size=str(slots.group_size) if slots.group_size else "not yet provided",
        traveler_group_type=slots.traveler_group_type or "not yet provided",
        missing_fields=missing_str,
        last_question_field=state.last_question_field or "(first message, no previous question)",
        itinerary_context=itinerary_context,
    )

    # Build messages with proper HumanMessage/AIMessage turns
    messages: list[BaseMessage] = [SystemMessage(content=system_prompt)]

    # Add conversation history as proper message turns (last 10 messages)
    for msg in state.history[-10:]:
        if msg.role == "user":
            messages.append(HumanMessage(content=msg.content))
        elif msg.role == "assistant":
            messages.append(AIMessage(content=msg.content))
        # Skip system messages

    # Add the user's current message as a HumanMessage
    messages.append(HumanMessage(content=user_message))

    interpreter_output: Optional[InterpreterOutput] = None
    try:
        interpreter_output = await invoke_with_fallback(
            "router", messages, structured_output=InterpreterOutput
        )
    except Exception as e:
        # ── Schema validation error → retry with manual JSON parsing ──
        # Groq's function-calling API validates tool call parameters before
        # Pydantic's BeforeValidator gets a chance to run. When the LLM
        # returns a list field as a JSON-encoded string (e.g.
        # interests='["history"]' instead of interests=["history"]), the
        # Groq API rejects it with a 400 error.
        #
        # Solution: fall back to plain-text JSON output, which bypasses
        # Groq's strict tool-calling validation. The BeforeValidator on
        # list fields (see ExtractedSlots) then handles the coercion
        # during Pydantic model_validate.
        msg_lower = str(e).lower()
        is_schema_error = any(
            kw in msg_lower
            for kw in ("tool call validation failed", "did not match schema",
                       "tool_use_failed", "invalid_request_error")
        )
        if is_schema_error:
            logger.warning(
                "[Interpreter] Schema validation error — falling back to manual JSON parsing"
            )
            try:
                # Append a JSON response instruction so the LLM knows to
                # output raw JSON instead of conversational text.
                import json as _json_module
                import re as _re_module

                json_prompt = (
                    "\n\nIMPORTANT: Respond with ONLY valid JSON matching this exact schema. "
                    "Do NOT include markdown fences, explanation, or any text "
                    "outside the JSON object.\n"
                    "Schema: "
                    "{\"action\": (str), "
                    "\"extracted\": {"  # … all ExtractedSlots fields
                    "\"destination_city\": (str|null), "
                    "\"destination_country\": (str|null), "
                    "\"duration_days\": (str|null), "
                    "\"interests\": (list[str]|null), "
                    "\"food_preferences\": (list[str]|null), "
                    "\"accommodation_preferences\": (list[str]|null), "
                    "…other fields null},"
                    "\"response\": (str)}"
                )
                fallback_messages = list(messages) + [
                    SystemMessage(content=json_prompt)
                ]
                raw_response = await invoke_with_fallback(
                    "router", fallback_messages
                )
                raw_text = raw_response.content
                # Strip markdown fences if present
                if raw_text.startswith("```"):
                    raw_text = _re_module.sub(
                        r"^```(?:json)?\s*\n?", "", raw_text
                    )
                    raw_text = _re_module.sub(
                        r"\n?```\s*$", "", raw_text
                    )
                raw_text = raw_text.strip()
                parsed_json = _json_module.loads(raw_text)
                interpreter_output = InterpreterOutput.model_validate(
                    parsed_json
                )
                logger.info(
                    "[Interpreter] Manual JSON parsing succeeded — "
                    "action=%s, interests=%s",
                    interpreter_output.action,
                    interpreter_output.extracted.interests,
                )
            except Exception as fallback_err:
                logger.error(
                    "[Interpreter] Manual JSON parsing also failed: %s",
                    fallback_err,
                )
                interpreter_output = None
        else:
            logger.error("Message interpreter LLM failed: %s", e)
            interpreter_output = None

    if interpreter_output:
        action = _normalize_action(interpreter_output.action)
        extracted = _build_extracted_dict(interpreter_output.extracted)
        response_text = interpreter_output.response
    else:
        logger.error("Message interpreter LLM failed after all retries")
        extracted = {}
        action = "answer_question"
        response_text = (
            "I understood your request, but I'm having trouble "
            "processing it on my end. Could you please rephrase that?"
        )

    # Safety override: if user is in hotel_selection phase and the LLM
    # chose something other than select_hotel, check if the message
    # sounds like they're picking a hotel.
    if state.phase == ConversationPhase.HOTEL_SELECTION and action != "select_hotel":
        msg_lower = user_message.lower()
        hotel_keywords = ["hotel", "pick ", "choose ", "select ", "i'll take",
                         "i want ", "number ", "first one", "second one", "third one",
                         "looks good", "go with", "stay at"]
        if any(kw in msg_lower for kw in hotel_keywords):
            logger.info(
                "[Interpreter] Safety override: '%s' → select_hotel (phase=%s, action=%s)",
                user_message[:60], state.phase.value, action,
            )
            action = "select_hotel"

    # Safety override: if user is in flight_selection phase and the LLM
    # chose something other than flight or approve actions, check if the
    # message sounds like a flight query.
    if state.phase == ConversationPhase.FLIGHT_SELECTION and action not in ("search_flights", "select_flight", "approve_itinerary"):
        msg_lower = user_message.lower()
        flight_keywords = ["fly", "flight", "from ", "airport", "book", "ticket", "plane", "class"]
        number_keywords = ["first", "second", "third", "1st", "2nd", "3rd", "pick ", "choose ", "i'll take", "i want ", "number ", "option"]
        if any(kw in msg_lower for kw in flight_keywords):
            logger.info(
                "[Interpreter] Safety override: '%s' → search_flights (phase=%s, action=%s)",
                user_message[:60], state.phase.value, action,
            )
            action = "search_flights"
        elif any(kw in msg_lower for kw in number_keywords):
            logger.info(
                "[Interpreter] Safety override: '%s' → select_flight (phase=%s, action=%s)",
                user_message[:60], state.phase.value, action,
            )
            action = "select_flight"

        # If the user provided a travel_date, round-trip flag, or return_date,
        # route back to search_flights so _handle_search_flights can use them.
        if extracted.get("travel_dates") or extracted.get("is_round_trip") is not None or extracted.get("return_date"):
            logger.info(
                "[Interpreter] Safety override: '%s' → search_flights (phase=%s)",
                user_message[:60], state.phase.value,
            )
            action = "search_flights"

    # The first flight question may offer the saved home city as a choice.
    # Resolve short replies deterministically so "yes" means that city and
    # "somewhere else" asks for a different origin instead of skipping flights.
    if state.phase == ConversationPhase.FLIGHT_SELECTION and state.last_question_field == "origin_city":
        msg_lower = user_message.lower().strip().rstrip(".!?")
        yes_answers = (
            "yes", "yeah", "yep", "sure", "okay", "ok", "that works", "sounds good",
            "looks good", "that's fine", "from there",
        )
        other_origin_phrases = (
            "another city", "somewhere else", "different city", "somewhere different",
            "elsewhere", "other city",
        )
        is_affirmative = any(
            msg_lower == answer or msg_lower.startswith(answer + " ") or msg_lower.startswith(answer + ",")
            for answer in yes_answers
        )
        wants_other_origin = any(phrase in msg_lower for phrase in other_origin_phrases)
        declines_saved_origin = msg_lower in {"no", "no thanks", "no thank you"}
        extracted_origin = extracted.get("origin_city")
        if (
            (wants_other_origin or declines_saved_origin)
            and (
                not extracted_origin
                or extracted_origin.casefold() == (state.slots.origin_city or "").casefold()
            )
        ):
            state.slots.origin_city = None
            action = "search_flights"
        elif extracted_origin:
            action = "search_flights"
        elif is_affirmative:
            if state.slots.origin_city:
                extracted["origin_city"] = state.slots.origin_city
            action = "search_flights"

    if (
        state.phase == ConversationPhase.FLIGHT_SELECTION
        and state.last_question_field == "destination_city"
        and extracted.get("destination_city")
    ):
        action = "search_flights"

    if state.phase == ConversationPhase.FLIGHT_SELECTION:
        msg_lower = user_message.lower().strip()
        retry_phrases = ("try again", "search again", "retry the search", "run it again")
        new_date_phrases = ("another date", "different date", "change the date")
        if any(phrase in msg_lower for phrase in retry_phrases):
            action = "search_flights"
        elif state.last_question_field == "travel_dates" and any(
            phrase in msg_lower for phrase in new_date_phrases
        ):
            state.slots.travel_dates = None
            state.slots.return_date = None
            action = "search_flights"

    if state.phase == ConversationPhase.FLIGHT_SELECTION and state.last_question_field == "return_date_confirmation":
        msg_lower = user_message.lower().strip().rstrip(".!?")
        skip_flight_phrases = ("skip flights", "no flights", "go to hotels", "don't need flights")
        is_skip = any(phrase in msg_lower for phrase in skip_flight_phrases)
        contains_date = _contains_calendar_date(msg_lower)
        if not is_skip:
            if contains_date and extracted.get("return_date"):
                state.last_question_field = "return_date"
                action = "search_flights"
            elif contains_date and extracted.get("travel_dates"):
                extracted["return_date"] = extracted.pop("travel_dates")
                state.last_question_field = "return_date"
                action = "search_flights"
            elif any(
                msg_lower == answer or msg_lower.startswith(answer + " ") or msg_lower.startswith(answer + ",")
                for answer in (
                    "yes", "yeah", "yep", "sure", "okay", "ok", "that works", "fine",
                    "looks good", "sounds good", "that's fine", "that is fine", "works for me",
                )
            ):
                extracted["return_date"] = None
                action = "search_flights"
            elif msg_lower.startswith("no") or any(
                phrase in msg_lower for phrase in ("another date", "different date", "come back later", "return later")
            ):
                extracted["return_date"] = None
                state.slots.return_date = None
                state.last_question_field = "return_date"
                action = "search_flights"

    if state.phase == ConversationPhase.FLIGHT_SELECTION and state.last_question_field == "return_date":
        msg_lower = user_message.lower().strip()
        if _contains_calendar_date(msg_lower) and extracted.get("return_date"):
            action = "search_flights"
        elif _contains_calendar_date(msg_lower) and extracted.get("travel_dates"):
            extracted["return_date"] = extracted.pop("travel_dates")
            action = "search_flights"

    # Safety override: if user is in itinerary_review phase and the LLM
    # chose something other than modify_itinerary, check if the message
    # sounds like a modification request.
    if state.phase == ConversationPhase.ITINERARY_REVIEW and action != "modify_itinerary":
        msg_lower = user_message.lower()
        modification_keywords = ["add ", "remove ", "delete ", "change ", "swap ", "switch ", "replace ", "update ", "modify ", "insert ", "include ", "exclude ", "put ", "drop ", "take out", "get rid of", "not", "don't", "instead", "different", "another", "reorder", "move ", "reschedule", "shorten", "extend", "replace", "prefer", "rather"]
        if any(kw in msg_lower for kw in modification_keywords):
            logger.info(
                "[Interpreter] Safety override: '%s' → modify_itinerary (phase=%s, action=%s)",
                user_message[:60], state.phase.value, action,
            )
            action = "modify_itinerary"

    # Safety guard: do NOT auto-force plan_trip during specialized phases.
    # In FLIGHT_SELECTION / HOTEL_SELECTION / BOOKING, the user is providing
    # specific input for those workflows (dates, hotel picks, payment choices).
    # The LLM may echo existing state fields (destination_city, duration_days)
    # into its structured output as context, which would incorrectly trigger
    # plan_trip here and overwrite the specialized phase.
    _specialized_phases = {
        ConversationPhase.FLIGHT_SELECTION,
        ConversationPhase.HOTEL_SELECTION,
        ConversationPhase.ITINERARY_REVIEW,
        ConversationPhase.BOOKING,
        ConversationPhase.COMPLETED,
    }
    if state.phase not in _specialized_phases:
        if interpreter_output is not None and any([
            interpreter_output.extracted.destination_city,
            interpreter_output.extracted.duration_days,
            interpreter_output.extracted.budget_level,
            interpreter_output.extracted.travel_style,
        ]):
            if extracted.get("destination_city") and extracted.get("duration_days"):
                # Only force plan_trip if interests are meaningfully provided
                # (non-empty list). The LLM's structured output may return `[]`
                # as a default for Optional[List[str]] fields, which should NOT
                # be treated as "interests provided."
                extracted_interests = extracted.get("interests")
                state_interests = state.slots.interests
                interests_ok = (
                    bool(extracted_interests)              # user actively provided interests this turn
                    or state_interests is not None          # already handled in a previous turn
                )
                if interests_ok and action not in ("approve_itinerary", "modify_itinerary"):
                    action = "plan_trip"

    return InterpretationResult(
        action=action,
        extracted=extracted,
        response=response_text,
    )
