# Project Memory and Change Log

Last updated: 2026-03-21

## Purpose
This file is the local memory for this repository.
Use it to keep:
- A stable map of how the codebase works.
- A chronological list of code changes.
- The reason for each change and how it was validated.

## Codebase Map
Entry points:
- `main.py`: End-to-end cinematic pipeline. Loads prompt/config, runs browser generation, extracts continuity frames, merges final output.
- `save_grok_cookies.py`: Interactive Arena login helper that saves verified Arena cookies.
- `grab_cookies.py`: Legacy Chrome cookie extraction helper.

Pipeline core (`pipeline/`):
- `config.py`: Loads `config.json`, defines core paths and defaults.
- `prompt_loader.py`: Parses prompt JSON into typed scene structures.
- `scene_scheduler.py`: Converts scenes to clip plans (currently 1 scene -> 1 clip).
- `grok_prompt_builder.py`: Builds concise generation prompts from scene metadata.
- `chrome_video_generator.py`: Chrome CDP automation for `/imagine` generation, downloads output clips.
- `frame_extractor.py`: Extracts last frame for continuity.
- `clip_manager.py`: Stores clip metadata and output file layout.
- `resume_manager.py`: Saves/loads run state in `data/pipeline_state.json`.
- `video_merger.py`: Merges clips to final MP4 with ffmpeg.

Supporting modules:
- Uploaders: `youtube_uploader.py`, `tiktok_uploader.py`, `facebook_uploader.py`.
- Narration/TTS: `tts_engine.py`, `tts_narrator.py`, `kokoro_narrator.py`, `elevenlabs_narrator.py`, `grok_narrator.py`.
- Other integrations: `chatgpt_client.py`, `veo3_client.py`, `reddit_fetcher.py`, `video_downloader.py`, `video_assembler.py`.

Data and outputs:
- Temporary clips: `data/temp_clips/`
- Frames: `data/frames/`
- Final output: `output/final_video.mp4`
- Account cookies: `credentials/accounts.json` and `credentials/arena_accounts.json`

## Runbook
- Fresh pipeline run: `python3 main.py --fresh`
- Auth only: `python3 main.py --auth`
- Arena cookie capture: `python3 save_grok_cookies.py [account_name]`

## Change History

### 2026-03-21 - Arena login verification and Arena-default pipeline routing
Files changed:
- `save_grok_cookies.py`
- `config.json`
- `pipeline/config.py`
- `pipeline/chrome_video_generator.py`
- `main.py`
- `.claude/agents/agent.agent.md`

What changed:
- Hardened Arena cookie saver to require a real login cookie (`arena-auth-prod-v1`) before saving.
- Split cookie sets into required auth, persisted auth, and auxiliary cookies.
- Switched default target URL from `https://grok.com` to `https://arena.ai`.
- Switched default profile from `grok_default` to `arena_default`.
- Made Chrome profile root dynamic (`chrome_arena_profile` for Arena URLs).
- Replaced hardcoded download referer with dynamic referer from current target URL.
- Added Arena account fallback loading in `main.py` from `credentials/arena_accounts.json` when no primary account is set.
- Replaced placeholder custom agent content with concrete Python automation instructions.

Why:
- Prevent false-positive cookie saves when user is not actually logged in.
- Ensure the generation pipeline uses Arena session/cookies and profile by default.
- Keep browser automation behavior consistent when target provider changes.

Validation:
- `python3 -m py_compile save_grok_cookies.py` passed.
- `python3 main.py --fresh` executed (environment-dependent success for remote generation).

## Template For Future Entries
Use this format for every future code change.

```
### YYYY-MM-DD - Short title
Files changed:
- file1
- file2

What changed:
- ...

Why:
- ...

Validation:
- command/result
```