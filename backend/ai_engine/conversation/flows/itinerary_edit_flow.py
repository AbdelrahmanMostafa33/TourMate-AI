"""Itinerary editing, enrichment, and post-edit optimization flow."""

import asyncio
import copy
import logging
from typing import Any, Optional

from ai_engine.conversation.conversation_state import ConversationState
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.agents.itinerary_modifier_agent import run_itinerary_modifier
from ai_engine.agents.edit_classifier_agent import (
    classify_edit,
    is_preference_edit,
    is_regenerate_edit,
    is_surgical_edit,
)
from ai_engine.agents.preference_reranker_agent import interpret_preference_adjustment
from ai_engine.services.pool_manager import merge_pool_enrichment, needs_database_query
from ai_engine.services.route_optimizer import optimize_itinerary_days
from ai_engine.tools.places_tool import get_places_for_city
from ai_engine.tools.slot_normalizer import map_accommodation_to_type
from ai_engine.conversation.orchestrator_rules import (
    _apply_accommodation_change,
    _is_accommodation_type_change,
    _might_need_preference_update,
    _format_itinerary,
)
from ai_engine.conversation.orchestrator_response_helpers import (
    _apply_adjustments_to_slots,
    _available_pool,
)
from ai_engine.observability import traced
from ai_engine.conversation.flows.dependencies import (
    WorkflowDependencies,
    default_workflow_dependencies,
)
from ai_engine.conversation.flows.itinerary_planning_flow import (
    _fallback_full_regeneration,
    _rerank_and_replan,
)

logger = logging.getLogger(__name__)

def _detect_affected_days(original: dict, modified: dict) -> list[int]:
    """Return day numbers whose stop lists changed."""
    affected: list[int] = []
    orig_days = {d.get("day_number"): d for d in original.get("days", []) if d.get("day_number") is not None}
    mod_days = {d.get("day_number"): d for d in modified.get("days", []) if d.get("day_number") is not None}

    for day_num in sorted(set(orig_days) | set(mod_days)):
        orig_ids = [s.get("id") for s in orig_days.get(day_num, {}).get("stops", [])]
        mod_ids = [s.get("id") for s in mod_days.get(day_num, {}).get("stops", [])]
        if orig_ids != mod_ids:
            affected.append(day_num)

    return affected

async def _post_edit_optimize(
    modified: dict,
    original: dict,
    classification: dict | None = None,
) -> tuple[dict, str | None]:
    """Post-edit optimization: rebalance clustered slots, then run OSRM routing.

    Returns:
        A tuple of (modified_itinerary, route_optimization_message_or_None).
        The message is suitable for appending to ``agent_messages``.
    """
    edit_type = (classification or {}).get("edit_type", "").upper()
    if edit_type in ("RE_THEME", "CHANGE_HOTEL"):
        return modified, None

    # Step 1: Rebalance slot clustering before route optimization
    from ai_engine.services.operations import _rebalance_clustered_slots
    try:
        rebalanced = _rebalance_clustered_slots(modified)
        if rebalanced is not modified:
            logger.info("[ConversationAgent] Rebalanced clustered slots after edit")
            modified = rebalanced
    except Exception as exc:
        logger.warning("[ConversationAgent] Slot rebalancing failed: %s", exc)

    # Step 2: Detect affected days for route optimization
    affected = _detect_affected_days(original, modified)
    target_day = (classification or {}).get("target_day")
    if target_day and target_day not in affected:
        affected.append(target_day)

    if not affected and edit_type in (
        "ADD_PLACE", "REPLACE_PLACE", "REORDER", "MOVE_DAY", "REMOVE",
        "SWAP", "ADD", "EXCHANGE", "UNKNOWN",
    ):
        affected = [d.get("day_number") for d in modified.get("days", []) if d.get("day_number") is not None]

    if not affected:
        return modified, None

    try:
        result = await optimize_itinerary_days(modified, day_numbers=affected)
        # Compute route stats for logging
        n_days = len(result.get("days", []))
        total_stops = sum(len(d.get("stops", [])) for d in result.get("days", []))
        total_travel = sum(
            d.get("total_travel_time_minutes", 0) for d in result.get("days", [])
        )
        route_msg = (
            f"[RouteOptimizer] Post-edit: {n_days} days, "
            f"{total_stops} stops, {total_travel:.0f} min total travel "
            f"(re-optimized {len(affected)} affected day(s))"
        )
        logger.info("[ConversationAgent] %s", route_msg)
        return result, route_msg
    except Exception as exc:
        logger.warning("[ConversationAgent] Post-edit route optimization failed: %s", exc)
        return modified, None

def _itinerary_response(
    state: ConversationState,
    modified: dict,
    image_features: Optional[VisionFeatures],
    agent_messages: list[str] | None = None,
    validation: dict | None = None,
) -> dict:
    """Build a standard itinerary response and update conversation state."""
    state.set_itinerary(
        modified,
        candidate_places=state.candidate_places,
        filtered_places=state.filtered_places,
    )
    destination = modified.get("destination", "your trip")
    days_list = modified.get("days", [])
    total_stops = sum(len(d.get("stops", [])) for d in days_list)
    num_days = len(days_list)
    # Concise message for modifications — the itinerary card will show the full
    # plan with all stops and details.  If the card doesn't render, this brief
    # summary still gives the user useful context.
    short_msg = f"Your {num_days}-day {destination} itinerary has been updated!"
    if total_stops:
        short_msg += f" ({total_stops} stop{'s' if total_stops > 1 else ''})"
    response = {
        "response_type": "itinerary",
        "message": short_msg,
        "itinerary": modified,
        "image_features": image_features,
        "pool_state": state.get_pool_state(),
        "ui": {"actions": ["replace_itinerary_card"]},
    }
    if agent_messages:
        response["agent_messages"] = agent_messages
    if state.slots.accommodation_preferences:
        response["accommodation_preferences"] = state.slots.accommodation_preferences
    if validation:
        response["validation"] = validation
    return response

def _modifier_blocked_response(
    state: ConversationState,
    modifier_note: str,
    image_features: Optional[VisionFeatures],
    agent_messages: list[str] | None = None,
) -> dict:
    """Return the unchanged itinerary with an explicit failure note (no full regen)."""
    msgs = list(agent_messages or [])
    if modifier_note:
        msgs.append(f"[ModifierAgent] {modifier_note}")
    message = _format_itinerary(state.itinerary)
    if modifier_note:
        message += f"\n\n⚠️ I couldn't apply that change: {modifier_note}"
    return {
        "response_type": "itinerary",
        "message": message,
        "itinerary": state.itinerary,
        "image_features": image_features,
        "pool_state": state.get_pool_state(),
        "agent_messages": msgs,
        "ui": {"actions": ["replace_itinerary_card"]},
        "accommodation_preferences": state.slots.accommodation_preferences or [],
    }

async def _apply_modifier_edit(
    state: ConversationState,
    effective_message: str,
    preferences: dict,
    classification: dict,
    original_itinerary: dict,
    image_features: Optional[VisionFeatures],
    agent_messages: list[str],
) -> dict | None:
    """Run modifier agent; return response dict if handled, else None."""
    modified = await run_itinerary_modifier(
        current_itinerary=original_itinerary,
        modification_request=effective_message,
        available_places=_available_pool(state),
        preferences=preferences,
        destination_city=state.slots.destination_city,
        destination_country=state.slots.destination_country,
    )
    modifier_note = modified.pop("_modifier_note", "")
    modifier_applied = _has_real_modifications(modified, original_itinerary)

    if modifier_applied:
        modified, route_msg = await _post_edit_optimize(modified, original_itinerary, classification)
        trailing_note = modified.pop("_modifier_note", "")
        if trailing_note:
            modifier_note = f"{modifier_note}\n{trailing_note}".strip()
        if modifier_note:
            agent_messages.append(f"[ModifierAgent] {modifier_note}")
        if route_msg:
            agent_messages.append(route_msg)
        return _itinerary_response(state, modified, image_features, agent_messages)

    if modifier_note and is_surgical_edit(classification):
        return _modifier_blocked_response(state, modifier_note, image_features, agent_messages)

    return None

async def _maybe_enrich_pools(
    state: ConversationState,
    modification_request: str,
    classification: dict | None = None,
) -> bool:
    """Enrich stored pools from DB when category coverage is insufficient."""
    if not state.slots.destination_city:
        return False

    need_db, reason = needs_database_query(
        modification_request,
        state.filtered_places,
        state.candidate_places,
        state.itinerary,
        classification,
    )
    if not need_db or reason not in (
        "missing_category",
        "missing_semantic",
        "insufficient_category",
        "low_coverage",
        "preference_shift",
    ):
        return False

    enriched = await _enrich_candidate_pool_by_category(
        modification_request=modification_request,
        destination_city=state.slots.destination_city,
        existing_pool=_available_pool(state),
    )
    if not enriched:
        return False

    existing_ids = {p.get("id") for p in _available_pool(state) if p.get("id")}
    new_places = [p for p in enriched if p.get("id") not in existing_ids]
    if not new_places:
        return False

    base_filtered = state.filtered_places or state.candidate_places or []
    state.filtered_places = merge_pool_enrichment(base_filtered, new_places)
    state.candidate_places = merge_pool_enrichment(state.candidate_places or [], new_places)
    logger.info(
        "[ConversationAgent] Enriched pools (%s) — filtered=%d candidate=%d",
        reason,
        len(state.filtered_places or []),
        len(state.candidate_places or []),
    )
    return True

def _has_real_modifications(mod: dict, orig: dict) -> bool:
    if mod is orig:
        return False

    orig_stop_ids = [s["id"] for d in orig.get("days", []) for s in d.get("stops", []) if s.get("id")]
    new_stop_ids = [s["id"] for d in mod.get("days", []) for s in d.get("stops", []) if s.get("id")]
    if orig_stop_ids != new_stop_ids:
        return True

    orig_themes = {d.get("day_number"): d.get("theme") for d in orig.get("days", []) if d.get("day_number") is not None}
    new_themes = {d.get("day_number"): d.get("theme") for d in mod.get("days", []) if d.get("day_number") is not None}
    if orig_themes != new_themes:
        return True

    orig_hotel_types = {h.get("accommodation_type") for h in orig.get("accommodation_suggestions", [])}
    new_hotel_types = {h.get("accommodation_type") for h in mod.get("accommodation_suggestions", [])}
    if orig_hotel_types != new_hotel_types:
        return True

    orig_hotel_ids = {h["id"] for h in orig.get("accommodation_suggestions", []) if h.get("id")}
    new_hotel_ids = {h["id"] for h in mod.get("accommodation_suggestions", []) if h.get("id")}
    if orig_hotel_ids != new_hotel_ids:
        return True

    def _stop_signature(itinerary: dict) -> list[tuple]:
        sig = []
        for day in itinerary.get("days", []):
            day_num = day.get("day_number")
            for stop in day.get("stops", []):
                sig.append((
                    day_num,
                    stop.get("id"),
                    stop.get("suggested_time_of_day"),
                ))
        return sig

    if _stop_signature(orig) != _stop_signature(mod):
        return True

    return False

async def _swap_accommodation_surgically(itinerary: dict, destination_city: str, acc_add: list[str]) -> dict | None:
    if not acc_add:
        logger.warning("[AccommodationSwap] Empty acc_add — nothing to swap")
        return None

    canonical_type = map_accommodation_to_type(acc_add)
    if not canonical_type:
        logger.warning("[AccommodationSwap] Could not map %r to a canonical type", acc_add)
        return None

    all_places = await get_places_for_city(destination_city)
    matching_hotels = [
        p for p in all_places
        if p.get("category") == "hotel"
        and (
            canonical_type in (p.get("accommodation_type") or "").lower()
            or (p.get("accommodation_type") or "").lower() in canonical_type
        )
    ]

    if not matching_hotels:
        logger.warning("[AccommodationSwap] No hotels matching type '%s' found in %s", canonical_type, destination_city)
        return None

    matching_hotels.sort(key=lambda h: h.get("rating", 0) or 0, reverse=True)
    top_hotels = matching_hotels[:5]
    acc_display = canonical_type.capitalize() or "Accommodation"
    for h in top_hotels:
        if not h.get("why_recommended"):
            h["why_recommended"] = (
                f"This {canonical_type} is highly-rated and aligns with your "
                f"preference for {acc_display.lower()} accommodation."
            )

    modified = copy.deepcopy(itinerary)
    modified["accommodation_suggestions"] = top_hotels
    logger.info("[AccommodationSwap] Swapped %d hotels with type '%s' — itinerary stops preserved", len(top_hotels), canonical_type)
    return modified

async def _enrich_candidate_pool_by_category(modification_request: str, destination_city: str, existing_pool: list[dict]) -> list[dict] | None:
    from ai_engine.services.operations import (
        _detect_category_hints,
        filter_places_by_semantics,
    )
    from ai_engine.tools.places_tool import get_places_for_city

    hints = _detect_category_hints(modification_request, pool=existing_pool)
    cats: list[str] = hints.get("category", [])
    subcats: list[str] = hints.get("sub_category", [])
    semantics: list[str] = hints.get("semantic", [])

    if not cats and not subcats and not semantics:
        logger.debug("[EnrichPool] No category hints in '%s'", modification_request[:60])
        return None

    all_places = await get_places_for_city(destination_city)
    if not all_places:
        return None

    matching = []
    for p in all_places:
        if subcats:
            p_sub = (p.get("sub_category") or "").lower()
            if p_sub not in subcats:
                continue
        elif cats:
            p_cat = (p.get("category") or "").lower()
            if p_cat not in cats:
                continue
        matching.append(p)

    if semantics:
        matching = filter_places_by_semantics(matching, semantics)

    if not matching:
        label = ", ".join(semantics or subcats or cats)
        logger.info("[EnrichPool] No places matching '%s' found in %s", label, destination_city)
        return None

    matching.sort(key=lambda p: p.get("rating", 0) or 0, reverse=True)
    matching = matching[:15]
    existing_ids = {p.get("id") for p in existing_pool if p.get("id")}
    new_places = [p for p in matching if p.get("id") not in existing_ids]

    if not new_places:
        logger.info("[EnrichPool] All matching places already in pool")
        return None

    enriched = list(existing_pool) + new_places
    label = ", ".join(subcats or cats)
    logger.info("[EnrichPool] Added %d new '%s' places to pool (total: %d)", len(new_places), label, len(enriched))
    return enriched

def _extract_adjustments_from_classification(classification: dict) -> dict:
    """Extract preference adjustment fields from the edit classification.

    When the classifier detected a preference edit (CHANGE_INTERESTS,
    CHANGE_BUDGET, CHANGE_PACE, CHANGE_PREFERENCES), it may have already
    populated the adjustment fields. Returns a dict in the same format as
    `interpret_preference_adjustment`, or an empty dict if no adjustments
    were found.
    """
    edit_type = (classification.get("edit_type") or "").upper()
    if edit_type not in ("CHANGE_INTERESTS", "CHANGE_BUDGET", "CHANGE_PACE", "CHANGE_PREFERENCES"):
        return {}

    adjustments: dict[str, Any] = {}

    interests_add = classification.get("interests_add")
    interests_remove = classification.get("interests_remove")
    if interests_add:
        adjustments["interests_add"] = interests_add
    if interests_remove:
        adjustments["interests_remove"] = interests_remove

    budget = classification.get("budget_level")
    if budget:
        adjustments["budget_level"] = budget

    style = classification.get("travel_style")
    if style:
        adjustments["travel_style"] = style

    pace = classification.get("pace")
    if pace:
        adjustments["pace"] = pace

    food_add = classification.get("food_preferences_add")
    food_remove = classification.get("food_preferences_remove")
    if food_add:
        adjustments["food_preferences_add"] = food_add
    if food_remove:
        adjustments["food_preferences_remove"] = food_remove

    rerank_reason = classification.get("rerank_reason")
    if rerank_reason:
        adjustments["rerank_reason"] = rerank_reason

    if adjustments:
        logger.info(
            "[EditClassifier] Using built-in adjustments: %s",
            adjustments,
        )

    return adjustments

@traced(name="modify_itinerary", tags=["conversation", "modify"], metadata={"component": "orchestrator"})
async def _handle_modify_itinerary(
    user_id: str,
    state: ConversationState,
    effective_message: str,
    router_result,
    image_features: Optional[VisionFeatures],
    token: Optional[str],
    dependencies: WorkflowDependencies | None = None,
) -> dict:
    # ── Early check: accommodation type change (e.g. "resorts instead of hotels") ──
    # This intercepts BEFORE the classifier so that accommodation type changes are
    # handled by _swap_accommodation_surgically (which replaces ALL hotels) rather
    # than the modifier agent (which only changes one hotel at a time).
    acc_type_change, star_class_change = _is_accommodation_type_change(effective_message) or (None, None)
    if acc_type_change and state.itinerary and state.slots.destination_city:
        logger.info(
            "[ConversationAgent] Intercepted accommodation type change: %s → '%s'",
            effective_message[:60], acc_type_change,
        )
        # Update slots with new accommodation preference
        _apply_accommodation_change(state.slots, acc_type_change, star_class=star_class_change)
        surgically_swapped = await _swap_accommodation_surgically(
            itinerary=state.itinerary,
            destination_city=state.slots.destination_city,
            acc_add=[acc_type_change],
        )
        if surgically_swapped:
            return _itinerary_response(
                state,
                surgically_swapped,
                image_features,
                agent_messages=[f"[AccommodationSwap] Updated all accommodations to {acc_type_change} — stops preserved"],
            )

    classification = await classify_edit(effective_message, state.itinerary)
    edit_type = classification.get("edit_type", "UNKNOWN")
    agent_messages = [f"[EditClassifier] {edit_type}: {classification.get('reasoning', '')}"]

    preferences = {
        "budget_level": state.slots.budget_level,
        "travel_style": state.slots.travel_style,
        "pace": state.slots.pace,
        "interests": state.slots.interests or [],
        "food_preferences": state.slots.food_preferences or [],
        "accommodation_preferences": state.slots.accommodation_preferences or [],
    }

    need_db, db_reason = needs_database_query(
        effective_message,
        state.filtered_places,
        state.candidate_places,
        state.itinerary,
        classification,
    )
    if need_db and db_reason == "regenerate_requested":
        logger.info("[ConversationAgent] Classifier requested full regeneration")
        return await _fallback_full_regeneration(
            user_id, state, effective_message, router_result, image_features, token,
            modifier_applied=False,
            accommodations_updated=False,
            show_fallback_note=False,
            dependencies=dependencies,
        )

    # Enrich pool BEFORE preference-shift / modifier paths so category-
    # matching places are available for reranking and delta edits.
    await _maybe_enrich_pools(state, effective_message, classification)

    # ── Shared preference adjustment ─────────────────────────────────
    # The edit classifier already includes adjustment fields for preference
    # edits (interests_add/remove, budget_level, pace, etc.). Use those
    # directly to save one LLM call. Only call interpret_preference_adjustment
    # as a fallback when the classifier didn't supply them.
    if _might_need_preference_update(classification):
        adjustments = _extract_adjustments_from_classification(classification)
        if not adjustments:
            adjustments = await interpret_preference_adjustment(
                effective_message, current_preferences=preferences
            )
    else:
        adjustments = {}

    if need_db and db_reason == "preference_shift":
        if adjustments:
            try:
                reranked = await asyncio.wait_for(
                    _rerank_and_replan(
                        user_id=user_id,
                        state=state,
                        adjustments=adjustments,
                        effective_message=effective_message,
                        image_features=image_features,
                    ), timeout=35.0
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[RerankReplan] Timeout (35s) for rerank — falling back to modifier agent"
                )
                reranked = None
            if reranked:
                return _itinerary_response(
                    state,
                    reranked["itinerary"],
                    image_features,
                    agent_messages + reranked.get("agent_messages", []),
                    reranked.get("validation"),
                )

        # Rerank failed — try the modifier agent before full regeneration.
        blocked = await _apply_modifier_edit(
            state, effective_message, preferences, classification,
            state.itinerary, image_features, agent_messages,
        )
        if blocked is not None:
            return blocked

        return await _fallback_full_regeneration(
            user_id, state, effective_message, router_result, image_features, token,
            modifier_applied=False,
            accommodations_updated=False,
            agent_messages=agent_messages,
            show_fallback_note=False,
            dependencies=dependencies,
        )

    if is_preference_edit(classification) and not is_surgical_edit(classification):
        if adjustments:
            acc_add = adjustments.get("accommodation_preferences_add") or []
            acc_remove = adjustments.get("accommodation_preferences_remove") or []
            if acc_add or acc_remove:
                _apply_adjustments_to_slots(state, adjustments)
                surgically_swapped = await _swap_accommodation_surgically(
                    itinerary=state.itinerary,
                    destination_city=state.slots.destination_city or "",
                    acc_add=acc_add,
                )
                if surgically_swapped:
                    return _itinerary_response(
                        state,
                        surgically_swapped,
                        image_features,
                        agent_messages + ["[AccommodationSwap] Updated accommodation — stops preserved"],
                    )
            else:
                try:
                    reranked = await asyncio.wait_for(
                        _rerank_and_replan(
                            user_id=user_id,
                            state=state,
                            adjustments=adjustments,
                            effective_message=effective_message,
                            image_features=image_features,
                        ), timeout=35.0
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "[RerankReplan] Timeout (35s) for rerank — falling back to modifier agent"
                    )
                    reranked = None
                if reranked:
                    return _itinerary_response(
                        state,
                        reranked["itinerary"],
                        image_features,
                        agent_messages + reranked.get("agent_messages", []),
                        reranked.get("validation"),
                    )

    if is_surgical_edit(classification) or not is_regenerate_edit(classification):
        blocked = await _apply_modifier_edit(
            state, effective_message, preferences, classification,
            state.itinerary, image_features, agent_messages,
        )
        if blocked is not None:
            return blocked

    # Modifier was unchanged — log transition
    logger.info(
        "[ConversationAgent] Modifier unchanged — trying preference re-ranking"
    )

    # Branch 3: fallback preference adjustment (only when adjustments exist)
    if adjustments:
        acc_add = adjustments.get("accommodation_preferences_add") or []
        if acc_add or adjustments.get("accommodation_preferences_remove"):
            _apply_adjustments_to_slots(state, adjustments)
            surgically_swapped = await _swap_accommodation_surgically(
                itinerary=state.itinerary,
                destination_city=state.slots.destination_city or "",
                acc_add=acc_add,
            )
            if surgically_swapped:
                return _itinerary_response(
                    state,
                    surgically_swapped,
                    image_features,
                    agent_messages + ["[AccommodationSwap] Updated accommodation — stops preserved"],
                )
        else:
            try:
                reranked = await asyncio.wait_for(
                    _rerank_and_replan(
                        user_id=user_id,
                        state=state,
                        adjustments=adjustments,
                        effective_message=effective_message,
                        image_features=image_features,
                    ), timeout=35.0
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[RerankReplan] Timeout (35s) for rerank — falling back to modifier agent"
                )
                reranked = None
            if reranked:
                return _itinerary_response(
                    state,
                    reranked["itinerary"],
                    image_features,
                    agent_messages + reranked.get("agent_messages", []),
                    reranked.get("validation"),
                )

    logger.info(
        "[ConversationAgent] Preference re-ranking failed or no adjustments"
    )

    logger.info("[ConversationAgent] Falling back to full pipeline regeneration")
    return await _fallback_full_regeneration(
        user_id, state, effective_message, router_result, image_features, token,
        modifier_applied=False,
        accommodations_updated=False,
        agent_messages=agent_messages,
        dependencies=dependencies,
    )
