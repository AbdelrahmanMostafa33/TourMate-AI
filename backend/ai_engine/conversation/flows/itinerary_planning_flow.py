"""Trip planning and regeneration workflows."""

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from typing import Iterator, Optional

from ai_engine.conversation.conversation_state import ConversationPhase, ConversationState
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.graph.state import TripProfile
from ai_engine.graph.graph_builder import trip_graph
from ai_engine.agents.preference_reranker_agent import interpret_preference_adjustment
from ai_engine.services.candidate_scorer import score_candidates
from ai_engine.agents.planning_agent import run_planning_agent
from ai_engine.services.route_optimizer import optimize_route
from ai_engine.services.itinerary_validator import validate_itinerary
from ai_engine.vision.multimodal_fusion import fuse_image_with_profile
from ai_engine.tools.profile_tool import load_trip_profile, load_mock_profile
from ai_engine.observability import traced
from ai_engine.evaluation.agent_metrics import agent_metrics
from ai_engine.llm import token_tracker
from ai_engine.evaluation.explainability import format_full_explanation
from ai_engine.conversation.flows.dependencies import (
    WorkflowDependencies,
    default_workflow_dependencies,
)
from ai_engine.conversation.orchestrator_rules import _build_conversation_context, _format_itinerary
from ai_engine.conversation.orchestrator_response_helpers import (
    _apply_adjustments_to_slots,
    _build_profile_from_slots,
)

logger = logging.getLogger(__name__)

@contextlib.contextmanager
def _track_pipeline_metrics() -> Iterator[None]:
    """Reset agent_metrics + token_tracker on entry, print the summary on exit.

    Wraps every pipeline entry point so metrics are always properly
    initialized and logged, even if the pipeline raises an exception.
    """
    agent_metrics.reset()
    token_tracker.reset()  # isolate per-run token data
    try:
        yield
    finally:
        agent_metrics.print_summary()

async def _fallback_full_regeneration(
    user_id: str,
    state: ConversationState,
    effective_message: str,
    router_result,
    image_features: Optional[VisionFeatures],
    token: Optional[str],
    modifier_applied: bool,
    accommodations_updated: bool,
    agent_messages: list[str] | None = None,
    show_fallback_note: bool = True,
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    state.transition_to(ConversationPhase.PLAN_GENERATION)
    state.plan_started_at = datetime.now(timezone.utc).isoformat()

    extracted = dict(router_result.extracted)
    # Merge existing special requests (from slots) with the modification prompt
    existing = state.slots.special_requests or []
    if isinstance(existing, str):  # backward compat: old Redis data may be a string
        existing = [existing]
    extracted["special_requests"] = list(existing) + [f"Modification: {effective_message}"]

    dependencies = dependencies or default_workflow_dependencies()
    result = await _handle_plan_trip(
        user_id, effective_message, extracted, image_features, token, state, dependencies
    )

    if agent_messages:
        result["agent_messages"] = agent_messages + result.get("agent_messages", [])

    if show_fallback_note and not modifier_applied and not accommodations_updated:
        message = result.get("message", "")
        fallback_note = (
            f"\n\n⚠️ Note: I couldn't find a place matching "
            f"\"{effective_message}\" in the available options. "
            "The itinerary above reflects the best available alternatives."
        )
        result["message"] = message + fallback_note

    if state.slots.accommodation_preferences:
        result["accommodation_preferences"] = state.slots.accommodation_preferences

    return result

@traced(name="rerank_and_replan", tags=["conversation", "rerank"], metadata={"component": "orchestrator"})
async def _rerank_and_replan(
    user_id: str,
    state: ConversationState,
    adjustments: dict,
    effective_message: str,
    image_features: Optional[VisionFeatures] = None,
    token: Optional[str] = None,
) -> dict | None:
    try:
        with _track_pipeline_metrics():
            updated_prefs = _apply_adjustments_to_slots(state, adjustments)
            profile = dict(_build_profile_from_slots(state.slots, user_id))
            for key in (
                "budget_level",
                "travel_style",
                "pace",
                "interests",
                "food_preferences",
                "accommodation_preferences",
            ):
                if updated_prefs.get(key) is not None:
                    profile[key] = updated_prefs[key]

            # ── Fuse image features into the profile if available ─────────────
            vision_agent_msgs: list[str] = []
            if image_features and image_features.confidence != "low":
                from ai_engine.graph.state import TripProfile
                profile_obj = TripProfile(**profile)
                fused = fuse_image_with_profile(profile_obj, image_features)
                profile = dict(fused)
                logger.info(
                    "[RerankReplan] Fused image features into profile: "
                    "interests=%s, style=%s, pace=%s, budget=%s",
                    image_features.interests,
                    image_features.travel_style,
                    image_features.pace,
                    image_features.budget_level,
                )
                vision_agent_msgs.append(
                    f"[VisionFusion] Merged image signals: "
                    f"interests={image_features.interests}, "
                    f"style={image_features.travel_style}, "
                    f"pace={image_features.pace}"
                )

            rerank_pool = state.filtered_places or state.candidate_places or []
            rerank_state = {
                "filtered_places": rerank_pool,
                "duration_days": state.slots.duration_days or 3,
                "destination_city": state.slots.destination_city or "",
                "destination_country": state.slots.destination_country,
                "profile": profile,
                "user_message": effective_message,
                "conversation_context": _build_conversation_context(state),
                "candidate_places": None,
                "draft_itinerary": None,
                "optimized_itinerary": None,
                "is_valid": None,
                "validation": None,
                "error": None,
                "planning_attempts": 0,
                "agent_messages": vision_agent_msgs,
            }

            rerank_state = await score_candidates(rerank_state)
            if rerank_state.get("error") or not rerank_state.get("candidate_places"):
                logger.warning("[RerankReplan] Ranking failed: %s", rerank_state.get("error", "no candidates"))
                return None

            rerank_state = await run_planning_agent(rerank_state)
            if rerank_state.get("error") or not rerank_state.get("draft_itinerary"):
                logger.warning("[RerankReplan] Planning failed: %s", rerank_state.get("error", "no draft"))
                return None

            rerank_state = await optimize_route(rerank_state)
            # Hotels are NOT selected during re-ranking — they are selected
            # after the user approves the itinerary to avoid wasting hotel
            # selections when the user makes multiple modifications.
            # Try validation with a short timeout so a slow validator
            # doesn't block the user, but a fast one still catches issues.
            try:
                rerank_state = await asyncio.wait_for(
                    validate_itinerary(rerank_state), timeout=10.0
                )
            except asyncio.TimeoutError:
                logger.warning("[RerankReplan] Validation timed out (10s) — proceeding without it")
            except Exception as exc:
                logger.warning("[RerankReplan] Validation error: %s — proceeding without it", exc)

            optimized = rerank_state.get("optimized_itinerary")
            if not optimized:
                logger.warning("[RerankReplan] No optimized itinerary after planning")
                return None

            logger.info("[RerankReplan] Success: %d days, %d total stops, valid=%s",
                        len(optimized.get("days", [])),
                        sum(len(d.get("stops", [])) for d in optimized.get("days", [])),
                        rerank_state.get("is_valid"))
            return {
                "itinerary": optimized,
                "candidate_places": rerank_state.get("candidate_places"),
                "filtered_places": rerank_pool,
                "agent_messages": rerank_state.get("agent_messages", []),
                "validation": rerank_state.get("validation"),
                "agent_metrics": agent_metrics.get_summary(),
            }

    except Exception as e:
        logger.exception("[RerankReplan] Unexpected error: %s", e)
        return None

@traced(name="plan_trip_pipeline", tags=["conversation", "pipeline"], metadata={"component": "orchestrator"})
async def _handle_plan_trip(
    user_id,
    user_message,
    extracted,
    image_features,
    token=None,
    state=None,
    dependencies: WorkflowDependencies | None = None,
):
    dependencies = dependencies or default_workflow_dependencies()
    with _track_pipeline_metrics():
        trip_id = getattr(state, 'trip_id', None) or user_id

        if state and state.slots.is_complete():
            profile = _build_profile_from_slots(state.slots, trip_id)
            logger.info("[ChatHandler] Built profile from slots: budget=%s, style=%s, pace=%s",
                        profile.get('budget_level'), profile.get('travel_style'), profile.get('pace'))
        elif token:
            try:
                profile = await load_trip_profile(trip_id=trip_id, token=token)
            except Exception as e:
                logger.warning("[ChatHandler] Failed to load real profile (%s), falling back to mock", e)
                profile = load_mock_profile(trip_id=trip_id)
        else:
            profile = load_mock_profile(trip_id=trip_id)

        if image_features and image_features.confidence != "low":
            profile = fuse_image_with_profile(profile, image_features)

        s = state.slots if state else None

        # ── Checkpoint: persist PLAN_GENERATION phase before pipeline starts ──
        #    Save the state to Redis so that if the server crashes during the
        #    long-running trip_graph.ainvoke() call, the plan_started_at and
        #    PLAN_GENERATION phase are not lost.  On reconnect, the timeout
        #    detection in _process_message_inner can reset SLOT_FILLING and
        #    inform the user, instead of rolling back to an older state.
        try:
            _checkpoint_mgr = await dependencies.session_manager_factory()
            if _checkpoint_mgr.is_connected:
                await _checkpoint_mgr.save(state)
        except Exception as _checkpoint_err:
            logger.warning(
                "[ConversationAgent] Failed to save pipeline checkpoint (non-fatal): %s",
                _checkpoint_err,
            )

        # Trip context is NOT appended to the user_message here because the
        # graph pipeline already receives `profile` (all preference data) and
        # `conversation_context` (conversation history).  Duplicating it in
        # user_message would send the same data 3×, wasting ~300 tokens.
        initial_state = {
            "user_id": user_id,
            "user_message": user_message,
            "profile": profile,
            "token": token,
            "trip_id": trip_id,
            "filtered_places": None,
            "candidate_places": None,
            "draft_itinerary": None,
            "optimized_itinerary": None,
            "is_valid": None,
            "validation": None,
            "planning_attempts": 0,
            "next_agent": None,
            "error": None,
            "intent_type": "plan_trip",
            "progress_queue_key": state.session_id if state else None,
            "destination_city": (s.destination_city if s else None) or extracted.get("destination_city"),
            "destination_country": (s.destination_country if s else None) or extracted.get("destination_country"),
            "duration_days": (s.duration_days if s else None) or extracted.get("duration_days"),
            "travel_dates": (s.travel_dates if s else None) or extracted.get("travel_dates"),
            "special_requests": (s.special_requests if s else None) or extracted.get("special_requests"),
            "group_size": (s.group_size if s else None) or extracted.get("group_size"),
            "traveler_group_type": (s.traveler_group_type if s else None) or extracted.get("traveler_group_type"),
            "missing_fields": extracted.get("missing_fields", []),
            "agent_messages": [],
        }

        conv_context = _build_conversation_context(state) if state else None
        if conv_context:
            initial_state["conversation_context"] = conv_context

        result_state = await trip_graph.ainvoke(initial_state)
        optimized = result_state.get("optimized_itinerary")
        pipeline_error = result_state.get("error")
        is_valid = result_state.get("is_valid")

        if optimized and is_valid:
            message = _format_itinerary(optimized)
        elif pipeline_error:
            logger.error("[ItineraryPlanning] Pipeline failed: %s", pipeline_error)
            message = (
                "I hit a snag putting your itinerary together. Your trip details "
                "are saved. Want me to try again?"
            )
        elif optimized:
            message = "The itinerary didn't pass quality checks. I'm generating a new version — one moment please."
        else:
            message = (
                "I hit a snag putting your itinerary together. Your trip details "
                "are saved. Want me to try again?"
            )

        candidate_places = result_state.get("candidate_places") or result_state.get("filtered_places")
        filtered_places = result_state.get("filtered_places")

        if state and optimized:
            state.set_itinerary(
                optimized,
                candidate_places=candidate_places,
                filtered_places=filtered_places,
            )
        elif state:
            state.transition_to(ConversationPhase.SLOT_FILLING)
            state.plan_started_at = None
            state.last_question_field = "retry_plan"

        profile_dict = None
        if state and state.slots.is_complete():
            p = _build_profile_from_slots(state.slots, trip_id)
            profile_dict = dict(p)

        # Build human-readable explanation from pipeline outputs
        validation_data = result_state.get("validation")
        explanation = format_full_explanation(
            itinerary=optimized,
            validation=validation_data,
            metrics=validation_data.get("metrics") if validation_data else None,
            profile=result_state.get("profile"),
            agent_messages=result_state.get("agent_messages", []),
        )

        # Log and attach agent performance metrics
        agent_metrics_summary = agent_metrics.get_summary()

        return {
            "response_type": "itinerary" if optimized else "clarification",
            "message": message,
            "itinerary": optimized,
            "profile": profile_dict,
            "image_features": image_features,
            "agent_messages": result_state.get("agent_messages", []),
            "validation": validation_data,
            "explanation": explanation,
            "agent_metrics": agent_metrics_summary,
            "pool_state": state.get_pool_state() if state else None,

        "ui": {"actions": ["replace_itinerary_card"]},    }
