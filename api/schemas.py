"""Pydantic schemas for API request/response payloads."""

from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


JobType = Literal["run_pipeline", "regenerate_scene"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


class AnimationInstructionsIn(BaseModel):
    main_actions: list[str] = Field(default_factory=list)
    camera_effects: list[str] = Field(default_factory=list)
    style: str = ""
    emotion_tone: str = ""


class AudioGuideIn(BaseModel):
    background_music: str = ""
    sound_effects: str = ""


class SceneIn(BaseModel):
    description: str
    narration: str = ""
    negative_prompt: str = ""
    reference_image: str = ""
    continuous_with_previous: bool = False
    animation_instructions: AnimationInstructionsIn = Field(default_factory=AnimationInstructionsIn)
    audio_guide: AudioGuideIn = Field(default_factory=AudioGuideIn)
    end_frame: str = ""
    scene_duration_seconds: int = 0


class SceneUpdateIn(BaseModel):
    description: Optional[str] = None
    narration: Optional[str] = None
    negative_prompt: Optional[str] = None
    reference_image: Optional[str] = None
    continuous_with_previous: Optional[bool] = None
    animation_instructions: Optional[AnimationInstructionsIn] = None
    audio_guide: Optional[AudioGuideIn] = None
    end_frame: Optional[str] = None
    scene_duration_seconds: Optional[int] = None


class StartPipelineIn(BaseModel):
    fresh: bool = False
    prompt_path: str = "prompt.json"
    headless: bool = False
    profile: Optional[str] = None


class RegenerateSceneIn(BaseModel):
    scene_id: int
    fresh: bool = False
    headless: bool = False
    profile: Optional[str] = None


class PromptToVideoIn(BaseModel):
    prompt: str
    headless: bool = False
    profile: Optional[str] = None


class JobOut(BaseModel):
    job_id: str
    job_type: JobType
    status: JobStatus
    created_at: str
    updated_at: str
    payload: dict
    result: dict = Field(default_factory=dict)
    error: str = ""
