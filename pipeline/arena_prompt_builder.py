"""Build concise prompts for Arena video generation."""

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
) -> str:
	"""Build an Arena /video prompt for this clip."""
	parts: list[str] = []

	parts.append(scene.description.strip())

	if scene.animation_instructions:
		ai = scene.animation_instructions
		if ai.main_actions:
			parts.append(f"Actions: {', '.join(ai.main_actions)}.")
		if ai.camera_effects:
			parts.append(f"Camera: {', '.join(ai.camera_effects)}.")
		if ai.style:
			parts.append(f"Style: {ai.style}.")
		if ai.emotion_tone:
			parts.append(f"Tone: {ai.emotion_tone}.")

	if has_reference_frame:
		parts.append(
			"Continue seamlessly from the attached reference frame. "
			"Maintain visual continuity in characters, lighting, palette, and environment."
		)

	if previous_clip_summary and has_reference_frame:
		parts.append(f"Previous scene: {previous_clip_summary}")

	result = " ".join(parts)
	if len(result) > 800:
		result = result[:797] + "..."

	logger.debug("Built prompt (%d chars): %s", len(result), result[:120])
	return result
