# backend/ai_engine/conversation/orchestrator.py
"""Chat orchestrator with Redis-backed session management.

Uses a message interpreter that replaces the previous 3-call pattern (intent parser +
clarification + general chat) with a single intelligent call that sees
full conversation history and current state.
"""

import asyncio
import logging
from collections import OrderedDict
from typing import Any, Optional

from ai_engine.conversation.conversation_dispatcher import _process_message_inner
from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.vision.image_analyzer import analyze_travel_image
from ai_engine.observability import traced, update_trace_metadata

# Domain flows live in focused modules. These aliases preserve the existing
# orchestration API for current callers and integration overrides.
from ai_engine.conversation.flows.flight_flow import (
    _extract_date_range,
    _handle_search_flights,
    _handle_select_flight,
    _parse_date_to_iso,
)
from ai_engine.conversation.flows.hotel_flow import (
    _handle_select_hotel,
    _run_hotel_selection_and_present,
)
from ai_engine.conversation.flows.itinerary_edit_flow import (
    _handle_modify_itinerary,
    _modifier_blocked_response,
)
from ai_engine.conversation.flows.itinerary_planning_flow import (
    _handle_plan_trip,
    trip_graph,  # Compatibility alias for existing orchestration overrides.
)
from ai_engine.conversation.flows.dependencies import (
    WorkflowDependencies,
    default_workflow_dependencies,
)

from ai_engine.conversation.orchestrator_response_helpers import (
    _build_booking_data,
    _build_image_review_message,
    _build_image_review_retry_message,
    _build_preference_summary,
    _card_backed_itinerary_response,
    _display_message_for_response,
    _fuse_pending_image_features,
    _stream_text,
)
from ai_engine.conversation.orchestrator_rules import (
    _apply_flight_change_updates,
    _flight_change_acknowledgment,
    _format_itinerary,
    _is_accommodation_type_change,
    _is_flight_change_request,
)

logger = logging.getLogger(__name__)

_MAX_USER_LOCKS = 512
_user_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()


def _log_itinerary_presence(
    response: dict | None,
    *,
    phase: str,
    source: str,
    user_id: str = "",
) -> None:
    """Log whether the itinerary is included or excluded in a response.

    Logs at INFO level with structured fields so log-parsing tools can
    filter and aggregate itinerary-inclusion patterns across phases.
    """
    if not response:
        logger.info(
            "[ItineraryLog] source=%s response=None — no response to inspect",
            source,
        )
        return

    itinerary_present = response.get("itinerary") is not None
    itinerary_is_dict = isinstance(response.get("itinerary"), dict)
    response_type = response.get("response_type", "?")
    action = response.get("action", "")
    has_ui = bool(response.get("ui"))

    if itinerary_is_dict:
        reason = "itinerary_present"
        days = len(response["itinerary"].get("days", []))
        stops = sum(len(d.get("stops", [])) for d in response["itinerary"].get("days", []))
        detail = f"days={days} stops={stops}"
    else:
        reason = "itinerary_absent"
        detail = "(key is None or missing)"

    logger.info(
        "[ItineraryLog] source=%s phase=%s response_type=%s action=%s "
        "itinerary_present=%s itinerary_is_dict=%s has_ui=%s reason=%s %s",
        source,
        phase,
        response_type,
        action or "-",
        itinerary_present,
        itinerary_is_dict,
        has_ui,
        reason,
        detail,
    )

# ── Shared Core ────────────────────────────────────────────────────────────────

@traced(name="process_message", tags=["conversation", "routing"], metadata={"component": "orchestrator"})
async def _process_message(
    user_id: str,
    state: ConversationState,
    effective_message: str,
    image_features: Optional[VisionFeatures],
    token: Optional[str],
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    """Core routing logic shared by handle_chat and handle_chat_stream."""
    dependencies = dependencies or default_workflow_dependencies()
    # Attach conversation history to LangSmith trace for visibility
    try:
        if state and hasattr(state, 'history') and state.history:
            summary = [
                {"role": m.role, "content_snippet": (m.content or "")[:120]}
                for m in state.history[-10:]
            ]
            update_trace_metadata({
                "conversation_history": summary,
                "phase": state.phase.value if state else "",
                "turn_count": state.turn_count,
            })
    except Exception:
        pass
    try:
        response = await _process_message_inner(
            user_id, state, effective_message, image_features, token, dependencies
        )
        _log_itinerary_presence(
            response,
            phase=state.phase.value if state else "?",
            source="process_message",
            user_id=user_id,
        )
        return response
    except Exception:
        logger.exception("[ConversationAgent] Unexpected error processing message for user %s", user_id)
        error_response = {
            "response_type": "chat",
            "message": "I ran into an unexpected issue. Please try again.",
            "itinerary": None,
            "image_features": None,
        }
        _log_itinerary_presence(
            error_response,
            phase=state.phase.value if state else "?",
            source="process_message_error",
            user_id=user_id,
        )
        return error_response


def _normalize_chat_text(value: str) -> str:
    """Keep assistant prose readable without rewriting structured data."""
    return value.replace(" — ", ", ").replace("—", ", ")


def _normalize_response_text(response: dict) -> dict:
    """Normalize only the user-facing message, preserving payload fields."""
    normalized = dict(response)
    message = normalized.get("message")
    if isinstance(message, str):
        normalized["message"] = _normalize_chat_text(message)
    return normalized


def _json_safe(value: Any) -> Any:
    """Convert cached turn responses to values supported by Redis JSON."""
    if hasattr(value, "model_dump"):
        return _json_safe(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _build_stream_result_data(
    response: dict,
    *,
    message: str,
    phase: str,
    session_id: str,
) -> Optional[dict]:
    """Build the structured result payload used by original and retried turns."""
    if not response or not (
        response.get("response_type") in {"itinerary", "booking", "booking_confirmed"}
        or _card_backed_itinerary_response(response)
        or response.get("validation")
        or response.get("flight_search_results")
        or response.get("flight_booking")
        or response.get("image_features")
        or response.get("accommodation_preferences")
    ):
        return None

    result_data = {
        "message": message,
        "response_type": response.get("response_type"),
        "phase": phase,
        "session_id": session_id,
        "ui": response.get("ui"),
    }
    if response.get("action"):
        result_data["action"] = response["action"]
    if response.get("itinerary") and _card_backed_itinerary_response(response):
        result_data["itinerary"] = response["itinerary"]

    for field_name in (
        "profile", "explanation", "agent_messages", "agent_metrics", "validation",
        "pool_state", "image_features", "accommodation_preferences",
    ):
        value = response.get(field_name)
        if value:
            result_data[field_name] = _json_safe(value)

    if response.get("accommodation_preferences") and response.get("itinerary"):
        accom_suggestions = response["itinerary"].get("accommodation_suggestions", [])
        if accom_suggestions:
            result_data["hotel_options"] = {
                "options": accom_suggestions,
                "accommodation_preferences": _json_safe(response["accommodation_preferences"]),
            }
    for field_name in (
        "booking_data", "flight_booking", "flight_search_results", "trip_type",
        "departure_date", "return_date", "cabin_class", "duration_days",
    ):
        if response.get(field_name):
            result_data[field_name] = _json_safe(response[field_name])
    return result_data


async def _stream_cached_turn(state: ConversationState, cached_turn: dict):
    response = cached_turn.get("response") or {}
    phase_value = cached_turn.get("phase", state.phase.value)
    message = _display_message_for_response(response, phase_value)
    yield {"type": "phase", "data": {"phase": phase_value}}
    async for chunk in _stream_text(message):
        yield chunk
    result_data = _build_stream_result_data(
        response,
        message=message,
        phase=phase_value,
        session_id=state.session_id,
    )
    if result_data:
        yield {"type": "result", "data": result_data}
    yield {"type": "done", "data": None}


def _prepare_message(user_message: Optional[str], image_features: Optional[VisionFeatures] = None) -> str:
    effective_message = (user_message or "").strip()
    if effective_message:
        return effective_message
    # Build a descriptive fallback when the user only uploaded an image
    # so the message interpreter can route the intent correctly.
    if image_features and image_features.confidence != "low":
        hints = []
        if image_features.interests:
            hints.append(f"interests={image_features.interests}")
        if image_features.travel_style:
            hints.append(f"style={image_features.travel_style}")
        if image_features.pace:
            hints.append(f"pace={image_features.pace}")
        if image_features.budget_level:
            hints.append(f"budget={image_features.budget_level}")
        signal = ", ".join(hints) if hints else "low-signal"
        return (
            f"[Image uploaded — analysis: {signal}] "
            "Plan a trip based on this image."
        )
    return "I uploaded an image for my trip."

async def _parse_image(image_bytes: Optional[bytes]) -> Optional[VisionFeatures]:
    if image_bytes:
        return await analyze_travel_image(image_bytes)
    return None

# ── Public API ─────────────────────────────────────────────────────────────────

def _get_user_lock(user_id: str) -> asyncio.Lock:
    if user_id in _user_locks:
        _user_locks.move_to_end(user_id)
    else:
        if len(_user_locks) >= _MAX_USER_LOCKS:
            for candidate_id, candidate_lock in tuple(_user_locks.items()):
                if not candidate_lock.locked():
                    del _user_locks[candidate_id]
                    break
        _user_locks[user_id] = asyncio.Lock()
    return _user_locks[user_id]

@traced(name="handle_chat", tags=["conversation", "entry_point"], metadata={"component": "orchestrator"})
async def handle_chat(
    user_id: str,
    user_message: str,
    image_bytes: Optional[bytes] = None,
    token: Optional[str] = None,
    session_id: Optional[str] = None,
    recovery_state: Optional[dict] = None,
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    dependencies = dependencies or default_workflow_dependencies()
    lock = _get_user_lock(user_id)
    async with lock:
        manager = await dependencies.session_manager_factory()
        state = await manager.resume_or_create(user_id, session_id, recovery_state=recovery_state)
        image_features = await _parse_image(image_bytes)
        effective_message = _prepare_message(user_message, image_features)
        response = await _process_message(
            user_id, state, effective_message, image_features, token, dependencies
        )
        await manager.save(state)
        await manager.extend_ttl(state.session_id)

        if response:
            response["session_id"] = state.session_id
            response["phase"] = state.phase.value

        _log_itinerary_presence(
            response,
            phase=state.phase.value if state else "?",
            source="handle_chat",
            user_id=user_id,
        )

        return response

async def handle_chat_stream(
    user_id,
    user_message,
    image_bytes=None,
    token=None,
    session_id=None,
    initial_pool_state=None,
    recovery_state=None,
    home_city=None,
    dependencies: WorkflowDependencies | None = None,
    turn_id: str | None = None,
):
    dependencies = dependencies or default_workflow_dependencies()
    lock = _get_user_lock(user_id)

    async with lock:
        manager = await dependencies.session_manager_factory()
        if turn_id and not session_id:
            session_id = await manager.get_turn_session_id(user_id, turn_id)
        state = await manager.resume_or_create(user_id, session_id, recovery_state=recovery_state)
        if turn_id:
            await manager.bind_turn_session(user_id, turn_id, state.session_id)
        if (
            home_city
            and not state.slots.origin_city
            and state.phase != ConversationPhase.FLIGHT_SELECTION
        ):
            state.slots.origin_city = home_city.strip()

        logger.info(
            "[DIAG][handle_chat_stream] ENTRY user=%s provided_session=%s recovery=%s -> "
            "restored_phase=%s dest=%s turn=%d hist_len=%d",
            user_id, session_id, (recovery_state is not None),
            state.phase.value, state.slots.destination_city,
            state.turn_count, len(state.history),
        )

        if initial_pool_state and not state.candidate_places:
            state.hydrate_pool(initial_pool_state)
            await manager.save(state)

        cached_turn = state.processed_turns.get(turn_id) if turn_id else None
        owns_turn_claim = False
        yield {
            "type": "session",
            "data": {
                "session_id": state.session_id,
                "phase": state.phase.value,
                "trip_id": state.trip_id,
                "duplicate": bool(cached_turn),
                "persisted": bool(cached_turn and cached_turn.get("persisted")),
            },
        }

        if cached_turn and cached_turn.get("persisted"):
            async for chunk in _stream_cached_turn(state, cached_turn):
                yield chunk
            return

        if turn_id:
            claim_result = await manager.claim_turn_processing(user_id, turn_id)
            owns_turn_claim = claim_result is True
            while claim_result is False:
                await asyncio.sleep(0.25)
                refreshed_state = await manager.load(state.session_id)
                if refreshed_state:
                    refreshed_turn = refreshed_state.processed_turns.get(turn_id)
                    if refreshed_turn:
                        state = refreshed_state
                        cached_turn = refreshed_turn
                        break
                claim_result = await manager.claim_turn_processing(user_id, turn_id)
                owns_turn_claim = claim_result is True

        if cached_turn:
            yield {
                "type": "session",
                "data": {
                    "session_id": state.session_id,
                    "phase": state.phase.value,
                    "trip_id": state.trip_id,
                    "duplicate": True,
                    "persisted": bool(cached_turn.get("persisted")),
                },
            }
            async for chunk in _stream_cached_turn(state, cached_turn):
                yield chunk
            return

        try:
            image_features = await _parse_image(image_bytes)
        except BaseException:
            if owns_turn_claim:
                await manager.release_turn_processing(user_id, turn_id)
            raise
        effective_message = _prepare_message(user_message, image_features)

        from ai_engine.graph.progress import get_progress_queue, remove_progress_queue

        progress_queue = get_progress_queue(state.session_id)
        pipeline_task = asyncio.create_task(
            _process_message(
                user_id, state, effective_message, image_features, token, dependencies
            )
        )

        # Always consume the progress queue while the pipeline is running,
        # regardless of the initial phase.  The phase may transition to
        # PLAN_GENERATION *inside* _process_message (e.g. after slot-filling
        # is complete), and graph nodes push progress events at that point.
        # Without this loop, progress events sit in the queue and are never
        # forwarded to the Flutter client.
        try:
            while not pipeline_task.done():
                try:
                    progress = await asyncio.wait_for(progress_queue.get(), timeout=0.1)
                    yield {"type": "progress", "data": progress}
                except asyncio.TimeoutError:
                    continue

            # Drain any remaining events after the task finishes.
            while True:
                try:
                    progress = await asyncio.wait_for(progress_queue.get(), timeout=0.1)
                    yield {"type": "progress", "data": progress}
                except asyncio.TimeoutError:
                    break
        finally:
            if not pipeline_task.done():
                pipeline_task.cancel()
                try:
                    await pipeline_task
                except asyncio.CancelledError:
                    pass
                if owns_turn_claim:
                    await manager.release_turn_processing(user_id, turn_id)
            else:
                try:
                    completed_response = pipeline_task.result()
                except BaseException:
                    if owns_turn_claim:
                        await manager.release_turn_processing(user_id, turn_id)
                else:
                    if turn_id:
                        cleaned_response = _normalize_response_text(completed_response)
                        for history_message in state.history:
                            if history_message.role == "assistant":
                                history_message.content = _normalize_chat_text(
                                    history_message.content
                                )
                        state.processed_turns[turn_id] = {
                            "response": _json_safe(cleaned_response),
                            "phase": state.phase.value,
                            "persisted": False,
                        }
                        while len(state.processed_turns) > 3:
                            state.processed_turns.pop(next(iter(state.processed_turns)))
                        await manager.save(state)
                    # Keep the distributed claim until the websocket route has
                    # committed its database side effects. A reconnect can
                    # replay this result without applying those effects twice.
            remove_progress_queue(state.session_id)

        response = await pipeline_task
        response = _normalize_response_text(response)
        for history_message in state.history:
            if history_message.role == "assistant":
                history_message.content = _normalize_chat_text(history_message.content)

        # Persist state to Redis with explicit failure checking.
        # If save fails silently, the next message will NOT find this
        # session and will create a fresh one — losing all collected
        # slots (destination, duration, interests, etc.).
        save_ok = await manager.save(state)
        if not save_ok:
            logger.error(
                "[ConversationAgent] FAILED to save session %s for user %s — "
                "state will be lost on next message! "
                "Phase=%s, destination=%s, duration=%s, history_len=%d",
                state.session_id, user_id,
                state.phase.value,
                state.slots.destination_city,
                state.slots.duration_days,
                len(state.history),
            )
        elif state.slots.destination_city:
            logger.info(
                "[ConversationAgent] Saved session %s for user %s — "
                "destination=%s, duration=%s, turn=%d",
                state.session_id, user_id,
                state.slots.destination_city,
                state.slots.duration_days,
                state.turn_count,
            )

        await manager.extend_ttl(state.session_id)
        phase_value = state.phase.value

    yield {"type": "phase", "data": {"phase": phase_value}}

    _log_itinerary_presence(
        response,
        phase=phase_value,
        source="handle_chat_stream",
        user_id=user_id,
    )

    message = _display_message_for_response(response, phase_value)
    async for chunk in _stream_text(message):
        yield chunk

    # Only yield a result event when there's meaningful structured data.
    # Skip it for simple clarification/chat responses that only stream text.
    # NOTE: We use _card_backed_itinerary_response instead of raw
    # "response.get("itinerary")" so that hotel modification responses
    # (which carry itinerary data silently for Flutter but don't need a
    # card refresh) don't trigger a result event with full itinerary data.
    if response and (
        response.get("response_type") == "itinerary"
        or response.get("response_type") == "booking"
        or response.get("response_type") == "booking_confirmed"
        or _card_backed_itinerary_response(response)
        or response.get("validation")
        or response.get("flight_search_results")
        or response.get("flight_booking")
        or response.get("image_features")
        or response.get("accommodation_preferences")
    ):
        result_data = {
            "message": message,
            "response_type": response.get("response_type"),
            "phase": phase_value,
            "session_id": state.session_id,
            "ui": response.get("ui"),
        }
        if response.get("action"):
            result_data["action"] = response["action"]

        # Itinerary data — only include when card-backed (avoids leaking
        # full itinerary into result events during hotel modifications).
        if response.get("itinerary") and _card_backed_itinerary_response(response):
            result_data["itinerary"] = response["itinerary"]

        # Common optional fields
        for field in ("profile", "explanation", "agent_messages", "agent_metrics", "validation", "pool_state", "image_features", "accommodation_preferences"):
            if response.get(field):
                result_data[field] = response[field].model_dump() if hasattr(response[field], "model_dump") else response[field]

        # Hotel options for the hotel_options card
        if response.get("accommodation_preferences") and response.get("itinerary"):
            accom_suggestions = response["itinerary"].get("accommodation_suggestions", [])
            if accom_suggestions:
                result_data["hotel_options"] = {
                    "options": accom_suggestions,
                    "accommodation_preferences": response["accommodation_preferences"],
                }

        # Booking data (flight + hotel selection for Flutter)
        if response.get("booking_data"):
            result_data["booking_data"] = response["booking_data"]

        # Flight booking data (for Flutter to process payment)
        has_fb = response.get("flight_booking")
        logger.info(
            "[StreamResult] flight_booking present=%s, keys=%s",
            bool(has_fb),
            list(has_fb.keys()) if isinstance(has_fb, dict) else "N/A",
        )
        if has_fb:
            # DEBUG: Check raw_offer inside flight_booking
            fb_raw = has_fb.get("raw_offer")
            logger.info(
                "[StreamResult] flight_booking.raw_offer present=%s, type=%s, is None=%s",
                "raw_offer" in has_fb if isinstance(has_fb, dict) else "N/A",
                type(fb_raw).__name__ if fb_raw is not None else "None",
                fb_raw is None,
            )
            if fb_raw is not None and isinstance(fb_raw, dict):
                logger.info(
                    "[StreamResult] flight_booking.raw_offer has %d keys: %s",
                    len(fb_raw),
                    list(fb_raw.keys())[:10],
                )
            result_data["flight_booking"] = response["flight_booking"]

        # Flight search results (for Flutter to display)
        if response.get("flight_search_results"):
            result_data["flight_search_results"] = response["flight_search_results"]

        # Flight metadata (trip type, dates)
        if response.get("trip_type"):
            result_data["trip_type"] = response["trip_type"]
        if response.get("departure_date"):
            result_data["departure_date"] = response["departure_date"]
        if response.get("return_date"):
            result_data["return_date"] = response["return_date"]
        if response.get("cabin_class"):
            result_data["cabin_class"] = response["cabin_class"]
        if response.get("duration_days"):
            result_data["duration_days"] = response["duration_days"]

        yield {"type": "result", "data": result_data}

    yield {"type": "done", "data": None}

# ── Helpers ────────────────────────────────────────────────────────────────────

# ── Flight Selection Helpers ───────────────────────────────────────────────
