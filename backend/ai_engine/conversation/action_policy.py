"""Deterministic, phase-aware conversation action policy."""

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ai_engine.conversation.conversation_state import (
    ConversationPhase,
    ConversationState,
    ExpectedAnswerType,
)

logger = logging.getLogger(__name__)


def _contains_calendar_date(text: str) -> bool:
    months = (
        "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        "jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
    )
    pattern = (
        rf"\b(?:\d{{4}}-\d{{1,2}}-\d{{1,2}}|"
        rf"\d{{1,2}}[/-]\d{{1,2}}(?:[/-]\d{{2,4}})?|"
        rf"(?:{months})\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?|"
        rf"\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{months})(?:\s+\d{{4}})?)\b"
    )
    return bool(re.search(pattern, text, re.IGNORECASE))


def _extract_interest_answer(text: str) -> list[str] | None:
    """Use a direct reply to the pending interests question when extraction misses it."""
    cleaned = re.sub(r"\s+", " ", text).strip().strip(" .!?")
    if not cleaned:
        return None

    normalized = cleaned.casefold()
    no_preference_answers = (
        "surprise me", "no preference", "no preferences", "anything",
        "whatever you recommend", "you choose", "pick for me", "up to you",
        "a mix", "mix it up", "i don't know", "i do not know",
    )
    if normalized in no_preference_answers:
        return []

    # A question or request for clarification is not an interest answer.
    if re.match(r"^(why|what|how|when|where|who|can you|could you|do you|is it|are you)\b", normalized):
        return None

    cleaned = re.sub(
        r"^(?:i(?:'m| am)?\s+(?:interested in|into|like|love|enjoy|prefer)|"
        r"interested in|into)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    interests = [
        item.strip(" .!?")
        for item in re.split(r"\s*(?:,|;|/|&|\band\b)\s*", cleaned, flags=re.IGNORECASE)
        if item.strip(" .!?")
    ]
    return interests or None


@dataclass(frozen=True)
class ActionDecision:
    """Normalized action plus explicit state updates for the dispatcher."""

    action: str
    extracted: dict[str, Any]
    slot_updates: dict[str, Any] = field(default_factory=dict)
    last_question_field: str | None = None


def normalize_action_for_phase(
    state: ConversationState,
    user_message: str,
    action: str,
    extracted: dict[str, Any],
) -> ActionDecision:
    """Return a phase-safe action without mutating conversation state."""
    extracted = dict(extracted)
    slot_updates: dict[str, Any] = {}
    next_question_field = None
    pending_question = state.pending_question
    question_field = pending_question.field if pending_question else None

    # Short replies such as "historical" are easy for the interpreter to
    # miss (or normalize to "history", which then fails a literal substring
    # check). The pending question disambiguates these as travel interests.
    if (
        question_field == "interests"
        and state.phase in (ConversationPhase.GREETING, ConversationPhase.SLOT_FILLING)
    ):
        interest_answer = _extract_interest_answer(user_message)
        if interest_answer is not None:
            if interest_answer:
                extracted["interests"] = interest_answer
            else:
                # Empty interest lists are ignored by TripSlots.merge because
                # model-produced empty lists are usually defaults. Apply this
                # explicit user opt-out directly instead.
                extracted.pop("interests", None)
                slot_updates["interests"] = []
            destination = extracted.get("destination_city") or state.slots.destination_city
            duration = extracted.get("duration_days") or state.slots.duration_days
            if destination and duration is not None:
                action = "plan_trip"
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
                "[ActionPolicy] Safety override: '%s' → select_hotel (phase=%s, action=%s)",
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
                "[ActionPolicy] Safety override: '%s' → search_flights (phase=%s, action=%s)",
                user_message[:60], state.phase.value, action,
            )
            action = "search_flights"
        elif any(kw in msg_lower for kw in number_keywords):
            logger.info(
                "[ActionPolicy] Safety override: '%s' → select_flight (phase=%s, action=%s)",
                user_message[:60], state.phase.value, action,
            )
            action = "select_flight"

        # If the user provided a travel_date, round-trip flag, or return_date,
        # route back to search_flights so _handle_search_flights can use them.
        if extracted.get("travel_dates") or extracted.get("is_round_trip") is not None or extracted.get("return_date"):
            logger.info(
                "[ActionPolicy] Safety override: '%s' → search_flights (phase=%s)",
                user_message[:60], state.phase.value,
            )
            action = "search_flights"

    # The first flight question may offer the saved home city as a choice.
    # Resolve short replies deterministically so "yes" means that city and
    # "somewhere else" asks for a different origin instead of skipping flights.
    if state.phase == ConversationPhase.FLIGHT_SELECTION and question_field == "origin_city":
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
            slot_updates["origin_city"] = None
            extracted.pop("origin_city", None)
            action = "search_flights"
        elif extracted_origin:
            action = "search_flights"
        elif is_affirmative:
            if state.slots.origin_city:
                extracted["origin_city"] = state.slots.origin_city
            action = "search_flights"

    if (
        state.phase == ConversationPhase.FLIGHT_SELECTION
        and question_field == "destination_city"
        and extracted.get("destination_city")
    ):
        action = "search_flights"

    # A bare affirmation does not contain a date. Keep it in the flight flow
    # so the search handler can ask for the departure date again. Without this
    # override, the router may return ask_clarification and the orchestrator
    # can mistake the complete trip slots for a request to plan another trip.
    if (
        state.phase == ConversationPhase.FLIGHT_SELECTION
        and question_field == "travel_dates"
        and pending_question.expected_answer == ExpectedAnswerType.DATE
    ):
        msg_lower = user_message.lower().strip().rstrip(".!?")
        affirmative_replies = (
            "yes", "yeah", "yep", "sure", "okay", "ok", "that works",
            "sounds good", "works for me", "that's fine", "that is fine",
        )
        is_affirmative = any(
            msg_lower == reply
            or msg_lower.startswith(reply + " ")
            or msg_lower.startswith(reply + ",")
            for reply in affirmative_replies
        )
        if is_affirmative and not extracted.get("travel_dates"):
            action = "search_flights"
        elif _contains_calendar_date(user_message):
            # The router may miss short forms such as "3rd Jan". The pending
            # date question gives us enough context to route and parse it.
            if not extracted.get("travel_dates"):
                extracted["travel_dates"] = user_message.strip()
            action = "search_flights"

    if state.phase == ConversationPhase.FLIGHT_SELECTION:
        msg_lower = user_message.lower().strip()
        retry_phrases = ("try again", "search again", "retry the search", "run it again")
        new_date_phrases = ("another date", "different date", "change the date")
        if any(phrase in msg_lower for phrase in retry_phrases):
            action = "search_flights"
        elif question_field == "travel_dates" and any(
            phrase in msg_lower for phrase in new_date_phrases
        ):
            slot_updates["travel_dates"] = None
            slot_updates["return_date"] = None
            extracted.pop("travel_dates", None)
            extracted.pop("return_date", None)
            action = "search_flights"

    if state.phase == ConversationPhase.FLIGHT_SELECTION and question_field == "return_date_confirmation":
        msg_lower = user_message.lower().strip().rstrip(".!?")
        skip_flight_phrases = ("skip flights", "no flights", "go to hotels", "don't need flights")
        is_skip = any(phrase in msg_lower for phrase in skip_flight_phrases)
        contains_date = _contains_calendar_date(msg_lower)
        if not is_skip:
            if contains_date:
                return_date = (
                    extracted.get("return_date")
                    or extracted.get("travel_dates")
                    or user_message.strip()
                )
                # The pending question disambiguates this date as the return
                # date. Do not let an LLM's duplicate travel_dates extraction
                # overwrite the already confirmed departure date.
                extracted["return_date"] = return_date
                extracted.pop("travel_dates", None)
                next_question_field = "return_date"
                action = "search_flights"
            elif any(
                msg_lower == answer or msg_lower.startswith(answer + " ") or msg_lower.startswith(answer + ",")
                for answer in (
                    "yes", "yeah", "yep", "sure", "okay", "ok", "that works", "fine",
                    "looks good", "sounds good", "that's fine", "that is fine", "works for me",
                )
            ):
                extracted["return_date"] = None
                extracted.pop("travel_dates", None)
                action = "search_flights"
            elif msg_lower.startswith("no") or any(
                phrase in msg_lower for phrase in ("another date", "different date", "come back later", "return later")
            ):
                extracted["return_date"] = None
                slot_updates["return_date"] = None
                extracted.pop("return_date", None)
                next_question_field = "return_date"
                action = "search_flights"

    if state.phase == ConversationPhase.FLIGHT_SELECTION and question_field == "return_date":
        msg_lower = user_message.lower().strip()
        if _contains_calendar_date(msg_lower):
            if not extracted.get("return_date"):
                extracted["return_date"] = extracted.get("travel_dates") or user_message.strip()
            extracted.pop("travel_dates", None)
            action = "search_flights"

    # A completed trip profile remains available after a temporary planning
    # failure. The typed pending question makes a short confirmation a retry.
    if (
        state.phase == ConversationPhase.SLOT_FILLING
        and question_field == "retry_plan"
        and state.slots.is_complete()
    ):
        msg_lower = user_message.lower().strip().rstrip(".!?")
        retry_replies = (
            "yes", "yeah", "yep", "sure", "ok", "okay", "try again", "retry",
            "go ahead", "please do", "plan it again", "plan my trip", "plan it",
        )
        if any(
            msg_lower == reply or msg_lower.startswith(reply + " ")
            for reply in retry_replies
        ):
            action = "plan_trip"

    # Safety override: if user is in itinerary_review phase and the LLM
    # chose something other than modify_itinerary, check if the message
    # sounds like a modification request.
    if state.phase == ConversationPhase.ITINERARY_REVIEW and action != "modify_itinerary":
        msg_lower = user_message.lower()
        modification_keywords = ["add ", "remove ", "delete ", "change ", "swap ", "switch ", "replace ", "update ", "modify ", "insert ", "include ", "exclude ", "put ", "drop ", "take out", "get rid of", "not", "don't", "instead", "different", "another", "reorder", "move ", "reschedule", "shorten", "extend", "replace", "prefer", "rather"]
        if any(kw in msg_lower for kw in modification_keywords):
            logger.info(
                "[ActionPolicy] Safety override: '%s' → modify_itinerary (phase=%s, action=%s)",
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
        has_planning_signal = any(
            extracted.get(field_name)
            for field_name in (
                "destination_city",
                "duration_days",
                "budget_level",
                "travel_style",
            )
        )
        if has_planning_signal and extracted.get("destination_city") and extracted.get("duration_days"):
            # Empty interest lists are model defaults, not user intent.
            interests_ok = bool(extracted.get("interests")) or state.slots.interests is not None
            if interests_ok and action not in ("approve_itinerary", "modify_itinerary"):
                action = "plan_trip"

    allowed_actions = {
        ConversationPhase.GREETING: {
            "ask_clarification", "answer_question", "plan_trip",
        },
        ConversationPhase.SLOT_FILLING: {
            "ask_clarification", "answer_question", "plan_trip",
        },
        ConversationPhase.IMAGE_REVIEW: {
            "ask_clarification", "answer_question", "plan_trip",
        },
        ConversationPhase.PLAN_GENERATION: {
            "ask_clarification", "answer_question",
        },
        ConversationPhase.ITINERARY_REVIEW: {
            "ask_clarification", "answer_question", "approve_itinerary",
            "modify_itinerary",
        },
        ConversationPhase.FLIGHT_SELECTION: {
            "ask_clarification", "answer_question", "approve_itinerary",
            "search_flights", "select_flight",
        },
        ConversationPhase.HOTEL_SELECTION: {
            "ask_clarification", "answer_question", "approve_itinerary",
            "modify_itinerary", "select_hotel",
        },
        ConversationPhase.BOOKING: {
            "ask_clarification", "answer_question", "approve_itinerary",
        },
        ConversationPhase.COMPLETED: {
            "ask_clarification", "answer_question",
        },
    }
    if action not in allowed_actions[state.phase]:
        logger.info(
            "[ActionPolicy] Rejected action=%s for phase=%s",
            action,
            state.phase.value,
        )
        action = "answer_question"

    return ActionDecision(
        action=action,
        extracted=extracted,
        slot_updates=slot_updates,
        last_question_field=next_question_field,
    )


def apply_action_decision(state: ConversationState, decision: ActionDecision) -> None:
    """Apply the policy's explicit state updates at the dispatcher boundary."""
    for field_name, value in decision.slot_updates.items():
        setattr(state.slots, field_name, value)
    if decision.last_question_field is not None:
        state.last_question_field = decision.last_question_field


def should_promote_clarification_to_plan(
    phase: ConversationPhase, action: str, slots_complete: bool
) -> bool:
    """Allow complete slot clarification to start planning only in setup phases."""
    return (
        action == "ask_clarification"
        and slots_complete
        and phase in {
            ConversationPhase.GREETING,
            ConversationPhase.SLOT_FILLING,
            ConversationPhase.IMAGE_REVIEW,
        }
    )
