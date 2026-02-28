"""
scene_scheduler.py — Plan clip generation for each scene.

Simple model: each scene in prompt.json becomes exactly ONE clip.
Grok generates ~5-7s clips.  The global 'target' field in prompt.json
sets the total video duration; the number of scenes determines the
number of clips.
"""

import logging
from dataclasses import dataclass, field
from typing import List

from pipeline.prompt_loader import Prompt, Scene

logger = logging.getLogger(__name__)


@dataclass
class ClipPlan:
    """Plan for a single clip within a scene."""
    scene_id: int
    clip_index: int         # always 0 (one clip per scene)
    duration: float         # estimated clip duration (target / scene_count)
    is_first: bool          # first clip in the whole video
    is_last: bool           # last clip in the whole video
    is_remainder: bool      # always False in 1-scene-1-clip model
    global_clip_index: int  # 0-based across ALL clips

    @property
    def clip_id(self) -> str:
        """Unique identifier: scene{N}_clip000."""
        return f"scene{self.scene_id}_clip{self.clip_index:03d}"


@dataclass
class ScenePlan:
    """Plan for a scene (always exactly one clip)."""
    scene: Scene
    clips: List[ClipPlan] = field(default_factory=list)

    @property
    def total_duration(self) -> float:
        return sum(c.duration for c in self.clips)

    @property
    def clip_count(self) -> int:
        return len(self.clips)


@dataclass
class Schedule:
    """Full generation schedule for the entire video."""
    scene_plans: List[ScenePlan] = field(default_factory=list)

    @property
    def total_clips(self) -> int:
        return sum(sp.clip_count for sp in self.scene_plans)

    @property
    def total_duration(self) -> float:
        return sum(sp.total_duration for sp in self.scene_plans)

    @property
    def all_clips(self) -> List[ClipPlan]:
        """Flat list of all clips in order."""
        result = []
        for sp in self.scene_plans:
            result.extend(sp.clips)
        return result


def build_schedule(prompt: Prompt, clip_duration: int = 7) -> Schedule:
    """
    Build a generation schedule from the prompt.

    Each scene becomes exactly one clip.  The clip_duration parameter
    is used as the estimated per-clip duration for logging, but Grok
    decides the actual length (~5-7s).

    Args:
        prompt: Loaded Prompt with scenes.
        clip_duration: Estimated clip length in seconds (for logging).

    Returns:
        Schedule with one clip per scene.
    """
    schedule = Schedule()
    num_scenes = len(prompt.scenes)

    # Use scene_duration_seconds from prompt, or fallback to clip_duration arg
    if hasattr(prompt, 'scene_duration_seconds') and prompt.scene_duration_seconds > 0:
        est_duration = float(prompt.scene_duration_seconds)
    else:
        est_duration = float(clip_duration)

    for idx, scene in enumerate(prompt.scenes):
        clip = ClipPlan(
            scene_id=scene.scene_id,
            clip_index=0,
            duration=est_duration,
            is_first=(idx == 0),
            is_last=(idx == num_scenes - 1),
            is_remainder=False,
            global_clip_index=idx,
        )

        scene_plan = ScenePlan(scene=scene, clips=[clip])
        schedule.scene_plans.append(scene_plan)

        logger.info(
            "Scene %d: 1 clip (~%.0fs) — %s",
            scene.scene_id,
            est_duration,
            scene.description[:60],
        )

    logger.info(
        "Schedule: %d scenes = %d clips, ~%ds total",
        num_scenes,
        schedule.total_clips,
        prompt.total_duration,
    )
    return schedule
