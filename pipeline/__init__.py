# Cinematic Video Generation Pipeline
# Automated AI video generation via Grok or Arena
#
# Modules:
#   prompt_loader            - Load/validate prompt.json scene definitions
#   scene_scheduler          - Plan 7s clip generation per scene
#   grok_prompt_builder      - Build prompts for Grok /imagine
#   grok_video_generator     - Grok /imagine scraper (cookie auth, botasaurus)
#   grok_adapter             - Botasaurus browser automation for Grok
#   grok_cookie_manager      - Persist/load Grok auth cookies (JSON)
#   botasaurus_video_generator - Arena AI video generation (botasaurus)
#   botasaurus_adapter       - Botasaurus browser automation for Arena
#   arena_account_manager    - Arena account creation, rotation, cooldowns
#   frame_extractor          - Extract last frame from clips (ffmpeg)
#   clip_manager             - Track/store/organize generated clips
#   video_merger             - Concatenate all clips into final video
#   pipeline_logger          - Structured logging with scene/clip context
#   resume_manager           - Checkpoint/resume for crash recovery
