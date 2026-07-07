# backend/ai_engine/vision/image_analyzer.py
"""Multimodal image analysis — extracts travel preferences from user-uploaded images.

Uses ``invoke_with_fallback`` (``ai_engine.llm.invoke``) with the ``vision``
agent role, which resolves to **Gemini 2.5 Flash** via the shared LLM registry.

This module implements FR #08 — multimodal input support.
"""

from __future__ import annotations

import json
import logging

import base64
from langchain_core.messages import HumanMessage

from ai_engine.llm.invoke import invoke_with_fallback, ModelUnavailableError
from ai_engine.prompts.vision_prompt import VISION_EXTRACTION_PROMPT
from ai_engine.schemas.vision_schema import VisionFeatures
from ai_engine.tools.json_utils import extract_json_from_llm_output
from ai_engine.vision.feature_extractor import extract_and_validate

from ai_engine.observability import traced

logger = logging.getLogger(__name__)

# Fallback model when gemini-3.8-flash is unavailable (503 etc.)
_VISION_FALLBACK_MODEL = "gemini-3.5-flash-lite"


@traced(name="vision_analyze_image", tags=["vision", "image_analysis"], metadata={"component": "image_analyzer"})
async def analyze_travel_image(image_bytes: bytes) -> VisionFeatures:
    """Analyse a travel-related image and extract structured preferences.

    Sends the image to Gemini 2.5 Flash via ``invoke_with_fallback`` (which
    handles key rotation, rate-limit backoff, and transient-error retry) and
    returns a validated ``VisionFeatures`` instance.

    The caller (orchestrator) merges the result into the user's trip profile
    via ``multimodal_fusion.fuse_image_with_profile()`` before the itinerary
    pipeline runs.

    Args:
        image_bytes: Raw image bytes (JPEG or PNG) from the upload request.

    Returns:
        A validated ``VisionFeatures`` model.  On any failure, returns the
        zero-signal fallback (``confidence="low"``) so the chat flow never
        crashes because of a bad image.
    """
    try:
        raw_response: str = await _call_vision_llm(image_bytes)

        # Extract JSON from LLM output (handles preamble, markdown fences,
        # trailing commentary).
        cleaned = extract_json_from_llm_output(raw_response)
        parsed = json.loads(cleaned)
        return extract_and_validate(parsed)

    except Exception as exc:
        logger.warning(
            "[Vision] Image analysis failed (%s): %r (falling back to low-confidence)",
            type(exc).__name__, exc,
        )
        return VisionFeatures.fallback()


def _extract_text_from_content(content) -> str:
    """Extract text from LLM response content, handling both string and list formats."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # Content parts list: extract text from each part
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and "text" in part:
                parts.append(part["text"])
            elif isinstance(part, dict) and "type" in part and part["type"] == "text":
                parts.append(part.get("text", ""))
        return "".join(parts)
    return str(content)


async def _call_vision_llm(image_bytes: bytes) -> str:
    """Build a multimodal message and invoke the vision LLM.

    Uses ``invoke_with_fallback`` so the call is automatically retried across
    available API keys with exponential backoff on transients.

    If ``gemini-3.8-flash`` returns persistent transient errors (e.g. 503
    model unavailability), falls back to ``gemini-3.5-flash-lite`` after a
    limited number of retries.
    """
    b64 = base64.b64encode(image_bytes).decode("utf-8")

    message = HumanMessage(content=[
        {
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        },
        {
            "type": "text",
            "text": VISION_EXTRACTION_PROMPT,
        },
    ])

    response = await invoke_with_fallback(
        agent_role="vision",
        messages=[message],
        max_transient_retries=1,
        fallback_models=[_VISION_FALLBACK_MODEL],
    )
    return _extract_text_from_content(response.content)