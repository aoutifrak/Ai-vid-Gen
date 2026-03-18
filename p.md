# Prompt Format Documentation

## `prompt.json` — Scene Definitions

The pipeline reads scene definitions from `prompt.json` in the project root.

### Top-Level Fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `tone` | string | ✅ | — | Visual/narrative tone (e.g. `"informational, dramatic, immersive documentary storytelling"`) |
| `theme` | string | ✅ | — | Project theme (e.g. `"ancient Persian engineering harnessing desert physics"`) |
| `bg_music` | string | ✅ | — | Background music style description |
| `voice` | string | ✅ | — | TTS voice name (`"daniel"`, `"none"` to skip narration) |
| `model` | string | ❌ | `""` | Video generation model: `"veo3"` for Veo 3 API, empty for Grok browser |
| `usegpt` | bool | ❌ | `true` | Whether to use ChatGPT for description generation (see below) |
| `img_up` | bool | ❌ | `false` | Upload last frame as reference image for scene continuity |
| `scene_duration_seconds` | int | ❌ | `6` | Duration of each scene clip in seconds (8 recommended for 1080p) |
| `scenes` | array | ✅ | — | List of scene objects |

### Scene Object

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `scene_id` | int | ✅ | — | Unique scene number (1-based, sequential) |
| `narration` | string | ✅ | — | Narration text (read aloud by TTS + used as context for visual description) |
| `description` | string | ❌ | `""` | Visual scene description for video generation. **Auto-generated if empty.** |
| `end_frame` | string | ❌ | `""` | Description of how the scene should end (for continuity with next scene) |
| `negative_prompt` | string | ❌ | `""` | What should NOT appear in the video. **Auto-generated if empty.** |

---

## `usegpt` Flag

Controls how scene descriptions are generated when `description` fields are empty.

### `usegpt: false` — Direct Mode (No ChatGPT)

Descriptions are auto-generated locally from the narration + theme + tone.
No browser automation or external AI is used.

The pipeline:
1. Takes each scene's `narration` text
2. Adds cinematic camera direction based on scene position (opening shot, tracking, aerial, etc.)
3. Combines with project `theme` and `tone`
4. Generates a standard negative prompt based on theme (e.g. no modern objects for historical themes)

**Best for:** Quick runs, testing, offline usage.

### `usegpt: true` — Batch GPT Mode (ChatGPT)

All scenes are sent to ChatGPT in a **single batch message** (not one by one).
Two AI characters generate and review the descriptions:

1. **Director** — Receivefs ALL scenes at once, generates DESCRIPTION + NEGATIVE for each
2. **Author** — Reviews ALL descriptions at once, improves quality and continuity

**Best for:** High-quality production, creative descriptions, complex visual storytelling.

---

## GPT Response Format

When using ChatGPT (`usegpt: true`), the Director and Author must respond in this exact format:

### Per-Scene Format (batch mode)

```
SCENE 1:  "gluetun": {
      "vpn_service_provider": "nordvpn",
      "vpn_type": "openvpn",
      "openvpn_config": "/gluetun/pl128.nordvpn.com.tcp.ovpn",
      "openvpn_user": "wngZ5y8MeV1DP1beGzn6S2Df",
      "openvpn_password": "fbxNxVU4LcEQigWbdpVogzY1",
      "openvpn_dir": "./openvpn"
  }
DESCRIPTION: [cinematic visual description — camera movement, lighting, actions, environment]
NEGATIVE: [comma-separated list of unwanted elements]

SCENE 2:
DESCRIPTION: [cinematic visual description]
NEGATIVE: [unwanted elements]

SCENE 3:
DESCRIPTION: [cinematic visual description]
NEGATIVE: [unwanted elements]
```

### DESCRIPTION Rules
- 3–4 sentences max
- Present tense, vivid visual language
- Camera movement + lighting + character actions + environment
- NO dialogue, NO voiceover, NO text overlays
- Flow naturally from previous scene's end frame
- Specific visual details: textures, colors, lighting, motion

### NEGATIVE Rules
- Comma-separated list of unwanted visual elements
- No instructive language ("no", "don't") — just list the items
- Examples: `modern buildings, cars, text overlay, watermark, blurry, low quality`
- Focus on: anachronisms, style breaks, quality issues
- Under 50 words

---

## Example `prompt.json`

```json
{
  "tone": "informational, dramatic, immersive documentary storytelling",
  "bg_music": "soft ney and santur ambience evolving with subtle percussion",
  "theme": "ancient Persian engineering harnessing desert physics to create ice",
  "voice": "daniel",
  "usegpt": false,
  "model": "veo3",
  "img_up": true,
  "scene_duration_seconds": 8,
  "scenes": [
    {
      "scene_id": 1,
      "narration": "In the heart of the desert, ancient Persian engineers built monuments to cold."
    },
    {
      "scene_id": 2,
      "narration": "Rising from the sand, the yakhchal waited for winter night.",
      "end_frame": "Close-up of frost forming on the yakhchal wall"
    },
    {
      "scene_id": 3,
      "narration": "Below the dome lies a pit deep enough to swallow the desert heat.",
      "description": "Camera slowly descends into the underground chamber...",
      "negative_prompt": "modern lighting, electricity, plastic"
    }
  ]
}
```

### Notes
- Scenes with an existing `description` are **never overwritten** — they skip generation
- The `negative_prompt` is passed to Veo 3 API as a separate parameter
- `end_frame` helps both GPT and the pipeline maintain visual continuity between scenes
- `model: "veo3"` uses Google Veo 3 API; omit or leave empty for Grok browser automation
