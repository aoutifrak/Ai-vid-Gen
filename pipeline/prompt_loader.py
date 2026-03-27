"""
prompt_loader.py — Load and parse prompt.json for the video pipeline.

Supports the rich prompt format with animation_instructions, audio_guide,
continuous_with_previous, and per-scene narration.
"""

import json
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Optional

logger = logging.getLogger(__name__)


@dataclass
class AnimationInstructions:
    """Per-scene animation directives."""
    main_actions: List[str] = field(default_factory=list)
    camera_effects: List[str] = field(default_factory=list)
    style: str = ""
    emotion_tone: str = ""


@dataclass
class AudioGuide:
    """Per-scene audio hints."""
    background_music: str = ""
    sound_effects: str = ""


@dataclass
class Scene:
    """A single scene from the prompt."""
    scene_id: int
    description: str
    narration: str = ""
    negative_prompt: str = ""
    reference_image: str = ""
    continuous_with_previous: bool = False
    animation_instructions: Optional[AnimationInstructions] = None
    audio_guide: Optional[AudioGuide] = None
    end_frame: str = ""
    scene_duration_seconds: int = 0


@dataclass
class Prompt:
    """Full prompt file — a collection of scenes."""
    scenes: List[Scene] = field(default_factory=list)
    scene_duration_seconds: int = 7
    total_duration: int = 0

    def __post_init__(self):
        if self.total_duration == 0 and self.scenes:
            self.total_duration = len(self.scenes) * self.scene_duration_seconds


def _parse_animation_instructions(data: dict) -> AnimationInstructions:
    """Parse animation_instructions from a JSON dict."""
    if not data or not isinstance(data, dict):
        return AnimationInstructions()
    return AnimationInstructions(
        main_actions=data.get("main_actions", []),
        camera_effects=data.get("camera_effects", []),
        style=data.get("style", ""),
        emotion_tone=data.get("emotion_tone", ""),
    )


def _parse_audio_guide(data: dict) -> AudioGuide:
    """Parse audio_guide from a JSON dict."""
    if not data or not isinstance(data, dict):
        return AudioGuide()
    return AudioGuide(
        background_music=data.get("background_music", ""),
        sound_effects=data.get("sound_effects", ""),
    )


def load_prompt(path: str | Path) -> Prompt:
    """
    Load prompt.json and return a Prompt object.

    Supports two formats:
    1. Flat array of scenes: [{scene_id: 1, ...}, ...]
    2. Object with scenes key: {scenes: [...], scene_duration_seconds: 7}
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Prompt file not found: {path}")

    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    # Detect format
    if isinstance(raw, list):
        scenes_data = raw
        scene_duration = 7
    elif isinstance(raw, dict):
        scenes_data = raw.get("scenes", [])
        scene_duration = raw.get("scene_duration_seconds", 7)
    else:
        raise ValueError(f"Invalid prompt format: expected list or dict, got {type(raw)}")

    scenes: List[Scene] = []
    for s in scenes_data:
        if not isinstance(s, dict):
            continue
        scene = Scene(
            scene_id=s.get("scene_id", len(scenes) + 1),
            description=s.get("description", ""),
            narration=s.get("narration", ""),
            negative_prompt=s.get("negative_prompt", ""),
            reference_image=s.get("reference_image", ""),
            continuous_with_previous=s.get("continuous_with_previous", False),
            animation_instructions=_parse_animation_instructions(
                s.get("animation_instructions")
            ),
            audio_guide=_parse_audio_guide(s.get("audio_guide")),
            end_frame=s.get("end_frame", ""),
            scene_duration_seconds=s.get("scene_duration_seconds", scene_duration),
        )
        scenes.append(scene)

    prompt = Prompt(
        scenes=scenes,
        scene_duration_seconds=scene_duration,
    )

    logger.info(
        "Loaded %d scenes from %s (duration: %ds each)",
        len(scenes), path.name, scene_duration,
    )
    return prompt
