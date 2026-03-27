"""
grok_prompt_builder.py — Build concise, effective prompts for Grok /imagine.

Combines the scene description, animation instructions, and audio guide
into a short prompt that Grok's video model understands well.
"""

import logging
from pipeline.prompt_loader import Prompt, Scene
from pipeline.scene_scheduler import ClipPlan

logger = logging.getLogger(__name__)


def build_prompt(
    prompt: Prompt,
    scene: Scene,
    clip: ClipPlan,
    previous_clip_summary: str = "",
    has_reference_frame: bool = False,
    include_narration: bool = False,
) -> str:
    """
    Build a Grok /imagine prompt for this clip.

    Args:
        prompt: The full Prompt object (for global settings).
        scene: The Scene being generated.
        clip: The ClipPlan for this specific clip.
        previous_clip_summary: Summary text from the previous clip.
        has_reference_frame: Whether reference frame images are attached.
        include_narration: Whether to include narration text so Grok
            generates the video with spoken narration built-in.

    Returns:
        A prompt string ready for Grok's /imagine input.
    """
    parts: list[str] = []

    # ── Core description ──
    parts.append(scene.description.strip())

    # ── Animation instructions ──
    if scene.animation_instructions:
        ai = scene.animation_instructions
        if ai.main_actions:
            actions = ", ".join(ai.main_actions)
            parts.append(f"Actions: {actions}.")
        if ai.camera_effects:
            camera = ", ".join(ai.camera_effects)
            parts.append(f"Camera: {camera}.")
        if ai.style:
            parts.append(f"Style: {ai.style}.")
        if ai.emotion_tone:
            parts.append(f"Tone: {ai.emotion_tone}.")

    # ── Continuity reference ──
    if has_reference_frame:
        parts.append(
            "Continue seamlessly from the attached reference frames. "
            "Maintain visual continuity in characters, lighting, color palette, "
            "and environment."
        )

    # ── Previous context ──
    if previous_clip_summary and has_reference_frame:
        parts.append(f"Previous scene: {previous_clip_summary}")

    # ── Narration (spoken dialogue for Grok to include in video) ──
    if include_narration and scene.narration:
        narration = scene.narration.strip()
        if narration:
            parts.append(f'Narration (voice-over spoken in the video): "{narration}"')

    result = " ".join(parts)

    # Keep it concise — Grok works best with shorter prompts
    if len(result) > 800:
        result = result[:797] + "..."

    logger.debug("Built prompt (%d chars): %s", len(result), result[:120])
    return result
