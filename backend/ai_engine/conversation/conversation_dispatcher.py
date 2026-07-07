"""Phase-aware action dispatcher for the travel conversation."""

from datetime import datetime, timedelta, timezone
from typing import Optional
import logging

from ai_engine.constants import PLAN_GENERATION_TIMEOUT_MINUTES
from ai_engine.conversation.action_policy import (
    apply_action_decision,
    normalize_action_for_phase,
    should_promote_clarification_to_plan,
)
from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState
from ai_engine.conversation.flows.dependencies import WorkflowDependencies
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.conversation.message_interpreter import classify_message
from ai_engine.conversation.flows.flight_flow import _handle_search_flights, _handle_select_flight
from ai_engine.conversation.flows.hotel_flow import _handle_select_hotel, _run_hotel_selection_and_present
from ai_engine.conversation.flows.itinerary_edit_flow import _handle_modify_itinerary
from ai_engine.conversation.flows.itinerary_planning_flow import _handle_plan_trip
from ai_engine.conversation.orchestrator_response_helpers import (
    _build_booking_data,
    _build_image_review_message,
    _build_image_review_retry_message,
    _build_preference_summary,
    _fuse_pending_image_features,
)
from ai_engine.conversation.orchestrator_rules import (
    _apply_flight_change_updates,
    _flight_change_acknowledgment,
    _format_itinerary,
    _is_accommodation_type_change,
    _is_flight_change_request,
)

logger = logging.getLogger(__name__)

async def _process_message_inner(
    user_id: str,
    state: ConversationState,
    effective_message: str,
    image_features: Optional[VisionFeatures],
    token: Optional[str],
    dependencies: WorkflowDependencies,
) -> dict:
    """Inner routing logic — wrapped by _process_message for error safety."""

    # ── CASE 1: System is currently generating itinerary ──────────────────
    if state.phase == ConversationPhase.PLAN_GENERATION:
        if state.plan_started_at:
            started = datetime.fromisoformat(state.plan_started_at)
            elapsed = datetime.now(timezone.utc) - started
            if elapsed > timedelta(minutes=PLAN_GENERATION_TIMEOUT_MINUTES):
                state.transition_to(ConversationPhase.SLOT_FILLING)
                state.plan_started_at = None
                response = {
                    "response_type": "clarification",
                    "message": (
                        "I hit a snag putting your itinerary together. Your trip "
                        "details are saved. Want me to try again?"
                    ),
                    "itinerary": None,
                    "image_features": None,
                }
                state.add_user_message(effective_message)
                state.last_question_field = "retry_plan"
                state.add_assistant_message(response["message"])
                return response

        response = {
            "response_type": "chat",
            "message": "I'm working on your personalized itinerary! It'll be ready shortly.",
            "itinerary": None,
            "image_features": None,
        }
        state.add_user_message(effective_message)
        if response.get("message"):
            state.add_assistant_message(response["message"])
        return response


    # ── CASE 2: IMAGE_REVIEW phase — user responding to image analysis ──
    if state.phase == ConversationPhase.IMAGE_REVIEW:
        # User uploaded another image — replace pending and show new review
        if image_features and image_features.confidence != "low":
            state.pending_image_features = image_features.model_dump()
            message = _build_image_review_message(image_features)
            response = {
                "response_type": "clarification",
                "message": message,
                "itinerary": None,
                "image_features": image_features,
            }
            state.add_user_message(effective_message, metadata={"action": "image_review"})
            state.add_assistant_message(response["message"])
            return response

        msg_lower = effective_message.lower().strip()

        # ── Check for confirmation ────────────────────────────────────────
        confirmation_keywords = (
            "yes", "yeah", "yep", "sure", "ok", "okay",
            "plan it", "plan", "go ahead", "let's do it", "let's go",
            "sounds good", "looks good", "that sounds good", "that looks good",
            "proceed", "continue", "correct", "right", "agree", "i agree",
            "make it", "do it", "perfect", "absolutely", "definitely",
        )
        rejection_keywords = (
            "no", "nope", "nah", "never mind", "forget it", "forget",
            "no thanks", "no thank you", "not really", "not interested",
            "start over", "reset", "cancel", "skip",
        )

        is_confirmed = any(
            msg_lower == kw or msg_lower.startswith(kw + " ") or msg_lower.startswith(kw + ",")
            or msg_lower.startswith(kw + ".") or msg_lower == kw + "!"
            for kw in confirmation_keywords
        )
        is_rejected = any(
            msg_lower == kw or msg_lower.startswith(kw + " ") or msg_lower.startswith(kw + ",")
            or msg_lower.startswith(kw + ".") or msg_lower == kw + "!"
            for kw in rejection_keywords
        )

        if is_confirmed:
            # User confirmed — fuse pending features into slots
            pending = state.pending_image_features
            if pending:
                _fuse_pending_image_features(state, pending)
                logger.info(
                    "[ConversationAgent] User confirmed image preferences — fused into slots"
                )
            state.pending_image_features = None

            # ── Check what slots are already filled ──────────────────────
            city = state.slots.destination_city
            duration = state.slots.duration_days
            state.slots.fill_defaults()

            if state.slots.is_complete():
                # All slots are filled — proceed directly to plan generation
                state.transition_to(ConversationPhase.PLAN_GENERATION)
                state.plan_started_at = datetime.now(timezone.utc).isoformat()
                response = await _handle_plan_trip(
                    user_id, effective_message, {}, image_features, token, state, dependencies
                )
                state.add_user_message(effective_message, metadata={"action": "confirm_image"})
                # Enrich with preference data for the pre-itinerary message
                if response and response.get("itinerary") and isinstance(response.get("itinerary"), dict):
                    _prefs = _build_preference_summary(state.slots)
                    if _prefs:
                        response["preference_summary"] = _prefs

                if response and response.get("message"):
                    state.add_assistant_message(response["message"])
                return response

            state.transition_to(ConversationPhase.SLOT_FILLING)

            if not city:
                message = (
                    "Great! I've noted your preferences from the photo. "
                    "Now, where would you like to go? I can plan a trip to cities like "
                    "Cairo, Luxor, Aswan, or anywhere else you're interested in."
                )
            elif not duration:
                message = (
                    "Great! I've noted your preferences from the photo, and "
                    "I see you're interested in visiting " + str(city) + ". "
                    "How many days would you like for your trip?"
                )
            else:
                missing = state.slots.missing_required()
                msg_parts = ["Great! I've noted your preferences from the photo."]
                msg_parts.append(" Let's plan your trip to " + str(city))
                if duration:
                    day_word = "day" + ("s" if duration != 1 else "")
                    msg_parts.append(" for " + str(duration) + " " + day_word)
                msg_parts.append("!")
                msg_parts.append(" Just a few more details: " + ", ".join(missing) + ".")
                message = "".join(msg_parts)
            response = {
                "response_type": "clarification",
                "message": message,
                "itinerary": None,
                "image_features": None,
            }
            state.add_user_message(effective_message, metadata={"action": "confirm_image"})
            state.add_assistant_message(response["message"])
            return response

        elif is_rejected:
            # User declined — discard image features and start fresh
            state.pending_image_features = None
            state.transition_to(ConversationPhase.SLOT_FILLING)
            logger.info(
                "[ConversationAgent] User declined image preferences — starting fresh"
            )

            message = (
                "No problem! Let's start fresh. "
                "Where would you like to go? I can plan a trip to cities like "
                "Cairo, Luxor, Aswan, or anywhere else you're interested in."
            )
            response = {
                "response_type": "clarification",
                "message": message,
                "itinerary": None,
                "image_features": None,
            }
            state.add_user_message(effective_message, metadata={"action": "reject_image"})
            state.add_assistant_message(response["message"])
            return response

        # ── Unclear response — ask again ──────────────────────────────────
        pending = state.pending_image_features
        if pending:
            message = _build_image_review_retry_message(pending)
        else:
            message = (
                "I'm not sure what you meant. Would you like me to plan a trip "
                "based on your photo? Just say 'yes' or 'no thanks'."
            )
        response = {
            "response_type": "clarification",
            "message": message,
            "itinerary": None,
            "image_features": None,
        }
        state.add_user_message(effective_message, metadata={"action": "image_review"})
        state.add_assistant_message(response["message"])
        return response

    # ── Fresh image upload in early phase → show review (intercept before interpreter) ──
    if (image_features and image_features.confidence != "low"
        and state.phase in (ConversationPhase.GREETING, ConversationPhase.SLOT_FILLING)):
        state.pending_image_features = image_features.model_dump()
        state.transition_to(ConversationPhase.IMAGE_REVIEW)
        message = _build_image_review_message(image_features)
        response = {
            "response_type": "clarification",
            "message": message,
            "itinerary": None,
            "image_features": image_features,
        }
        state.add_user_message(effective_message, metadata={"action": "image_uploaded"})
        state.add_assistant_message(response["message"])
        return response


    # ── STEP 1: Call message interpreter ──────────────────────────────────
    router_result = await classify_message(state, effective_message)
    decision = normalize_action_for_phase(
        state,
        effective_message,
        router_result.action,
        router_result.extracted,
    )
    apply_action_decision(state, decision)
    router_result.action = decision.action
    router_result.extracted = decision.extracted
    state.slots.merge(router_result.extracted)
    state.add_user_message(effective_message, metadata={"action": router_result.action})

    # ── Guard: clear hallucinated interests ────────────────────────────────
    # The LLM sometimes manufactures default interests (e.g. ["history",
    # "sightseeing"]) when the user only provides a destination + duration.
    # If the user's message doesn't mention any of the extracted interests,
    # the interests are likely hallucinated — clear them back to None so
    # the downstream safety check (which guards against None) catches it.
    # Only check current-turn extraction (router_result.extracted), NOT
    # state.slots.interests which includes interests from prior turns.
    # CRITICAL: Only run this guard during GREETING/SLOT_FILLING where interests
    # haven't been confirmed yet. Once past those phases, interests have been
    # used to generate the itinerary and must NOT be cleared.
    if state.phase in (ConversationPhase.GREETING, ConversationPhase.SLOT_FILLING):
        extracted_interests = router_result.extracted.get("interests")
        if extracted_interests and effective_message:
            msg_lower = effective_message.lower()
            user_mentioned = any(
                interest.lower() in msg_lower
                for interest in extracted_interests
            )
            if not user_mentioned:
                logger.info(
                    "[ConversationAgent] Cleared hallucinated interests=%s "
                    "from message: %.60s",
                    extracted_interests, effective_message,
                )
                state.slots.interests = None

    # ── STEP 2: Fuse image features into slots if available ───────────────
    image_acknowledgment = None
    if image_features and image_features.confidence != "low":
        img_interests = image_features.interests
        if img_interests:
            existing_interests = state.slots.interests or []
            existing_lower = {i.lower() for i in existing_interests}
            for interest in img_interests:
                if interest.lower() not in existing_lower:
                    existing_interests.append(interest)
                    existing_lower.add(interest.lower())
            state.slots.interests = existing_interests
            logger.info(
                "[ConversationAgent] Fused image interests into slots: %s",
                img_interests,
            )
            image_acknowledgment = f"I noticed your interest in {', '.join(img_interests[:3])} from your photo!"

    action = router_result.action

    logger.info(
        "[DIAG][action_routing] user=%s phase=%s action=%s dest=%s turn=%d message=%.80s",
        user_id, state.phase.value, action,
        state.slots.destination_city, state.turn_count,
        effective_message,
    )

    # ── HANDLE COMPLETED STATE — terminal (one conversation = one trip) ──
    if state.phase == ConversationPhase.COMPLETED:
        if action == "answer_question":
            # Allow answering general questions about the finalized trip
            message = router_result.response
            if image_acknowledgment:
                message = f"{image_acknowledgment} {message}"
            response = {
                "response_type": "chat",
                "message": message,
                "itinerary": state.itinerary,
                "image_features": image_features,
            }
            if response.get("message"):
                state.add_assistant_message(response["message"])
            return response

        # Block all other actions — one conversation, one trip only
        logger.info("[ConversationAgent] Blocked action '%s' in COMPLETED phase (terminal)", action)
        response = {
            "response_type": "chat",
            "message": "Your trip has been finalized! I can answer questions about your trip, but I cannot make changes or start a new trip in this conversation.",
            "itinerary": state.itinerary,
            "image_features": image_features,
        }
        if response.get("message"):
            state.add_assistant_message(response["message"])
        return response

    # ── SAFETY OVERRIDE ────────────────────────────────────────────────────
    # Flight change requests can arrive after flight selection has moved on.
    # The interpreter may route these as hotel picks, itinerary edits, or booking
    # choices depending on the current phase. Detect the cheap intent here and
    # send the user back through the existing flight search path.
    flight_change = None
    if state.phase in (
        ConversationPhase.FLIGHT_SELECTION,
        ConversationPhase.HOTEL_SELECTION,
        ConversationPhase.BOOKING,
    ):
        flight_change = _is_flight_change_request(
            effective_message,
            router_result.extracted,
        )

    if flight_change:
        logger.info(
            "[FlightChangeRequest] Intercepted during phase=%s updates=%s",
            state.phase.value, flight_change,
        )
        state.transition_to(ConversationPhase.FLIGHT_SELECTION)
        state.slots.selected_flight_offer = None
        _apply_flight_change_updates(state, flight_change)

        response = await _handle_search_flights(
            state, effective_message, router_result, image_features, dependencies,
        )
        acknowledgement = _flight_change_acknowledgment(flight_change)
        if response.get("message"):
            response["message"] = f"{acknowledgement}\n\n{response['message']}"
        if response.get("message"):
            state.add_assistant_message(response["message"])
        return response

    if should_promote_clarification_to_plan(
        state.phase, action, state.slots.is_complete()
    ):
        action = "plan_trip"

    # ── BOOKING phase: route "1" / "2" / pay / do it later → approve ────
    if state.phase == ConversationPhase.BOOKING and action != "approve_itinerary":
        msg_lower = effective_message.lower()
        booking_keywords = ["1", "2", "pay", "do it later", "skip", "later",
                          "not now", "book later", "pay later"]
        if any(kw in msg_lower for kw in booking_keywords):
            logger.info(
                "[ConversationAgent] Booking phase override: '%s' → approve_itinerary",
                effective_message[:60],
            )
            action = "approve_itinerary"

    # Safety net: if LLM misroutes approve/confirm during review phases,
    # force the correct action so the user isn't asked about interests.
    if state.phase in (ConversationPhase.ITINERARY_REVIEW, ConversationPhase.FLIGHT_SELECTION, ConversationPhase.HOTEL_SELECTION) and action not in ("approve_itinerary", "modify_itinerary"):
        msg_lower = effective_message.lower().strip()
        approve_keywords = ["approve", "confirm", "looks good", "they all look good",
                           "looks great", "i approve", "i confirm", "looks perfect",
                           "all good"]
        if any(msg_lower == kw or msg_lower.startswith(kw + " ") or msg_lower.startswith(kw + ".")
               or msg_lower == kw + "!" or msg_lower.startswith(kw + ",")
               for kw in approve_keywords):
            logger.info(
                "[ConversationAgent] Itinerary review override: '%s' => approve_itinerary "
                "(was %s, phase=%s)",
                effective_message[:60], action, state.phase.value,
            )
            action = "approve_itinerary"

    if action in ("ask_clarification", "plan_trip") and not state.slots.is_complete():
        missing = state.slots.missing_required()
        if missing:
            state.last_question_field = missing[0]
    elif not (
        state.phase == ConversationPhase.FLIGHT_SELECTION
        and action in ("search_flights", "ask_clarification")
    ):
        state.last_question_field = None

    response = None

    # ── ACTION: PLAN TRIP ──────────────────────────────────────────────────
    if action == "plan_trip":
        if state.phase == ConversationPhase.GREETING:
            state.transition_to(ConversationPhase.SLOT_FILLING)

        # ── Safety check: ask for interests before planning ─────────────
        # The LLM sometimes chooses "plan_trip" even when interests are
        # still None (not provided).  Before filling defaults and proceeding
        # to plan generation, check if interests are genuinely missing.
        if state.slots.interests is None:
            logger.info(
                "[ConversationAgent] Interests missing despite plan_trip action — "
                "redirecting to ask_clarification"
            )
            state.transition_to(ConversationPhase.SLOT_FILLING)
            state.last_question_field = "interests"
            city = state.slots.destination_city or "your destination"
            duration = f"{state.slots.duration_days}-day " if state.slots.duration_days else ""
            message = (
                f"A {duration}trip to {city} sounds fun. What do you enjoy when you travel? "
                "Maybe history, food, or art. Or say 'surprise me' and I'll pick a mix for you."
            )
            if image_acknowledgment:
                message = f"{image_acknowledgment} {message}"
            response = {
                "response_type": "clarification",
                "message": message,
                "itinerary": None,
                "image_features": image_features,
            }
            if response.get("message"):
                state.add_assistant_message(response["message"])
            return response

        state.slots.fill_defaults()

        if state.slots.is_complete():
            state.transition_to(ConversationPhase.PLAN_GENERATION)
            state.plan_started_at = datetime.now(timezone.utc).isoformat()
            response = await _handle_plan_trip(
                user_id, effective_message, router_result.extracted, image_features, token, state, dependencies
            )
        else:
            if state.phase != ConversationPhase.SLOT_FILLING:
                state.transition_to(ConversationPhase.SLOT_FILLING)
            message = router_result.response
            if image_acknowledgment:
                message = f"{image_acknowledgment} {message}"
            response = {
                "response_type": "clarification",
                "message": message,
                "itinerary": None,
                "image_features": image_features,
            }

    # ── ACTION: ASK CLARIFICATION ──────────────────────────────────────────
    elif action == "ask_clarification":
        if state.phase == ConversationPhase.GREETING:
            state.transition_to(ConversationPhase.SLOT_FILLING)
        if (
            state.phase == ConversationPhase.FLIGHT_SELECTION
            and state.last_question_field == "travel_dates"
        ):
            message = (
                "I still need a departure date before I can search for flights. "
                "What date would you like to leave?"
            )
        elif (
            state.phase == ConversationPhase.FLIGHT_SELECTION
            and state.last_question_field == "origin_city"
        ):
            message = "Which city would you like to fly from?"
        elif (
            state.slots.interests is None
            and state.slots.destination_city
            and state.slots.duration_days
        ):
            message = (
                f"A {state.slots.duration_days}-day trip to {state.slots.destination_city} sounds fun. "
                "What do you enjoy when you travel? Maybe history, food, or art. "
                "Or say 'surprise me' and I'll pick a mix for you."
            )
            state.last_question_field = "interests"
        else:
            message = router_result.response
        if image_acknowledgment:
            message = f"{image_acknowledgment} {message}"
        response = {
            "response_type": "clarification",
            "message": message,
            "itinerary": None,
            "image_features": image_features,
        }

    # ── ACTION: SELECT HOTEL (during hotel_selection phase) ───────────────
    elif action == "select_hotel" and state.phase == ConversationPhase.HOTEL_SELECTION:
        response = await _handle_select_hotel(
            state, effective_message, router_result, image_features, dependencies,
        )

    # ── ACTION: APPROVE EXISTING ITINERARY ──────────────────────────────────
    elif action == "approve_itinerary":
        # Check accommodation type change FIRST, regardless of phase,
        # so it's applied whether we go to FLIGHT_SELECTION or HOTEL_SELECTION.
        acc_type_change, star_class_change = _is_accommodation_type_change(
        effective_message,
        current_preferences=state.slots.accommodation_preferences,
    ) or (None, None)
        if acc_type_change or star_class_change is not None:
            logger.info(
                "[ConversationAgent] Accommodation type change '%s' intercepted during approval (deferred to _run_hotel_selection_and_present)",
                acc_type_change,
            )

        # ── If in BOOKING phase, user approves → proceed to COMPLETED ──
        if state.phase == ConversationPhase.BOOKING:
            state.transition_to(ConversationPhase.COMPLETED)
            booking_data = _build_booking_data(state)
            flight_booking = None
            has_offer = state.slots.selected_flight_offer is not None
            logger.info(
                "[ApproveBooking] selected_flight_offer present=%s",
                has_offer,
            )
            if state.slots.selected_flight_offer:
                selected = state.slots.selected_flight_offer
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
            final_message = _format_itinerary(state.itinerary, approved=True)
            response = {
                "response_type": "booking_confirmed",
                "message": final_message + "\n\n💳 You can now proceed to payment through the app.",
                "itinerary": state.itinerary,
                "booking_data": booking_data,
                "flight_booking": flight_booking,
                "image_features": image_features,
                "action": "approve_itinerary",
            }

        # ── If already in HOTEL_SELECTION ──────────────────────────────
        elif state.phase == ConversationPhase.HOTEL_SELECTION:
            # If the user asked for an accommodation type change (e.g. "provide resorts"),
            # re-run hotel selection with the new preference instead of finalizing.
            if acc_type_change or star_class_change is not None:
                logger.info(
                    "[ConversationAgent] Re-running hotel selection with type '%s'",
                    acc_type_change,
                )
                response = await _run_hotel_selection_and_present(
                    state, effective_message, image_features,
                    acc_type_change=acc_type_change,
                    star_class_change=star_class_change,
                    dependencies=dependencies,
                )
            else:
                hotels = (state.itinerary or {}).get("accommodation_suggestions", [])
                if hotels:
                    state.itinerary["selected_hotel"] = hotels[0]
                state.approve_itinerary(itinerary_id=None)
                if state.itinerary and state.itinerary.get("accommodation_suggestions"):
                    final_message = _format_itinerary(state.itinerary, approved=True)
                    response = {
                          "response_type": "itinerary",
                        "message": final_message,
                        "itinerary": state.itinerary,
                        "image_features": None,
                        "action": "approve_itinerary",
                        "ui": {"actions": ["replace_itinerary_card"]},
                    }
                else:
                    response = {
                        "response_type": "chat",
                        "message": router_result.response,
                        "itinerary": None,
                        "image_features": None,
                    }

        # ── If in FLIGHT_SELECTION, "approve" means skip flights → show hotels ──
        elif state.phase == ConversationPhase.FLIGHT_SELECTION:
            # User is done with flights (or doesn't want them), proceed to hotels
            response = await _run_hotel_selection_and_present(
                state, effective_message, image_features, dependencies=dependencies,
            )

        # ── First-time approval: ask about flights before hotels ──
        else:
            state.transition_to(ConversationPhase.FLIGHT_SELECTION)
            state.last_question_field = "origin_city"
            if state.slots.origin_city:
                message = (
                    f"Your itinerary looks great! I have {state.slots.origin_city} saved as your home city. "
                    "Want me to look for flights from there, choose another departure city, or skip flights?"
                )
            else:
                message = (
                    "Your itinerary looks great! Want me to look at flights too? "
                    "If so, which city would you leave from? You can also skip flights."
                )
            response = {
                "response_type": "chat",
                "message": message,
                "itinerary": state.itinerary,
                "image_features": image_features,
                "action": "approve_itinerary",
            }

    # ── ACTION: SEARCH FLIGHTS (during flight_selection phase) ─────────────
    elif action == "search_flights" and state.phase == ConversationPhase.FLIGHT_SELECTION:
        response = await _handle_search_flights(
            state, effective_message, router_result, image_features, dependencies,
        )

    # ── ACTION: SELECT FLIGHT (during flight_selection phase) ──────────────
    elif action == "select_flight" and state.phase == ConversationPhase.FLIGHT_SELECTION:
        response = await _handle_select_flight(
            state, effective_message, router_result, image_features, dependencies,
        )

    # ── ACTION: MODIFY EXISTING ITINERARY ───────────────────────────────────
    elif action == "modify_itinerary":
        if state.phase == ConversationPhase.ITINERARY_REVIEW:
            response = await _handle_modify_itinerary(
                user_id, state, effective_message, router_result, image_features, token,
                dependencies,
            )
        elif state.phase == ConversationPhase.HOTEL_SELECTION:
            # During hotel selection, accommodation type changes (e.g. "provide resorts")
            # should re-run hotel selection, not return the full itinerary.
            acc_type_change, star_class_change = _is_accommodation_type_change(
                    effective_message,
                    current_preferences=state.slots.accommodation_preferences,
                ) or (None, None)
            if acc_type_change or star_class_change is not None:
                response = await _handle_select_hotel(
                    state, effective_message, router_result, image_features, dependencies,
                )
            else:
                response = {
                    "response_type": "chat",
                    "message": router_result.response,
                    "itinerary": None,
                    "image_features": image_features,
                }
        else:
            response = {
                "response_type": "chat",
                "message": router_result.response,
                "itinerary": None,
                "image_features": image_features,
            }

    # ── ACTION: ANSWER A QUESTION ──────────────────────────────────────────
    elif action == "answer_question":
        message = router_result.response
        if image_acknowledgment:
            message = f"{image_acknowledgment} {message}"
        include_itinerary = state.phase == ConversationPhase.ITINERARY_REVIEW
        response = {
            "response_type": "chat",
            "message": message,
            "itinerary": state.itinerary if include_itinerary else None,
            "image_features": image_features,
        }
        # When the LLM misroutes a modification (e.g. "remove outdoors") as
        # answer_question, the itinerary data is still present but the card
        # would be suppressed because response_type is "chat" not "itinerary".
        # Adding the replace_itinerary_card action ensures the card renders.
        if include_itinerary and state.itinerary:
            response["ui"] = {"actions": ["replace_itinerary_card"]}

    # ── DEFAULT ACTION ─────────────────────────────────────────────────────
    else:
        message = router_result.response or "I'm here to help!"
        if image_acknowledgment:
            message = f"{image_acknowledgment} {message}"
        response = {
            "response_type": "chat",
            "message": message,
            "itinerary": None,
            "image_features": image_features,
        }

    # Enrich itinerary responses with preference data for the pre-itinerary message
    if response and response.get("itinerary") and isinstance(response.get("itinerary"), dict):
        _prefs = _build_preference_summary(state.slots)
        if _prefs:
            response["preference_summary"] = _prefs

    if response and response.get("message"):
        state.add_assistant_message(response["message"])

    return response
