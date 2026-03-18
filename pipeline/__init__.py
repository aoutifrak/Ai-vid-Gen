# Cinematic Video Generation Pipeline
# Automated AI video generation using CamoufFox + Grok
#
# Modules:
#   prompt_loader           - Load/validate prompt.json scene definitions
#   scene_scheduler         - Plan 7s clip generation per scene
#   grok_prompt_builder     - Build prompts for Grok (first, continuation, transition)
#   camufox_video_generator - Browser automation for Grok video generation
#   frame_extractor         - Extract last frame from clips (ffmpeg)
#   clip_manager            - Track/store/organize generated clips
#   video_merger            - Concatenate all clips into final video
#   pipeline_logger         - Structured logging with scene/clip context
#   resume_manager          - Checkpoint/resume for crash recovery
#   account_manager         - Multi-account rotation and management
#   grok_account_creator    - Auto-create Grok accounts via temp mail (mail.tm)
#   captcha_solver          - Free captcha solving (audio challenge / capsolver API)
