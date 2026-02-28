# YouTube Shorts Hook & Thumbnail Extractor

Extracts the opening hooks (first 3–5 seconds of spoken words or captions) and high-resolution thumbnails from all Shorts on the **@ZOO_RIRE** YouTube channel.

## Output

A CSV file (`shorts_hooks.csv`) with columns:

| Headline (Hook) | Video URL | Platform | Duration | Thumbnail URL |
|---|---|---|---|---|
| *First 3-5s of speech* | `https://youtube.com/shorts/...` | YouTube Shorts | `0:30` | `https://...` |

Thumbnails are also downloaded locally to the `thumbnails/` folder.

---

## Setup

### 1. Install Python dependencies

```bash
pip install -r requirements.txt
```

### 2. Install FFmpeg (required for speech-to-text fallback)

FFmpeg is needed by **pydub** to process audio files.

```bash
# Debian/Ubuntu/Kali
sudo apt install ffmpeg

# macOS (Homebrew)
brew install ffmpeg

# Windows (Chocolatey)
choco install ffmpeg
```

> **Note:** If you skip FFmpeg, the script will still work — it will just use captions only and skip the speech-to-text fallback for videos without subtitles.

### 3. Run the script

```bash
python extract_shorts.py
```

---

## How It Works

1. **Fetch all Shorts** from the channel using `yt-dlp` (much more reliable than `pytube`).
2. **Enrich metadata** for each video (exact duration, best thumbnail URL).
3. **Extract captions** using `youtube-transcript-api` — grabs text from the first 0–5 seconds.
4. **Fallback to speech-to-text** if no captions exist — downloads the first 5 seconds of audio and runs Google Speech Recognition (supports French and English).
5. **Download thumbnails** to a local `thumbnails/` folder.
6. **Save everything** to `shorts_hooks.csv`.

---

## Configuration

Edit the top of `extract_shorts.py` to change:

| Variable | Default | Description |
|---|---|---|
| `CHANNEL_HANDLE` | `ZOO_RIRE` | YouTube channel handle (without `@`) |
| `HOOK_MAX_SECONDS` | `5.0` | How many seconds of captions/speech to grab |
| `OUTPUT_CSV` | `shorts_hooks.csv` | Output CSV filename |
| `THUMBNAILS_DIR` | `thumbnails` | Folder for downloaded thumbnails |

---

## Troubleshooting

| Issue | Solution |
|---|---|
| `No Shorts found` | Verify the channel handle is correct and has Shorts |
| `speech_recognition not installed` | Run `pip install SpeechRecognition pydub` |
| Audio conversion fails | Install FFmpeg (see above) |
| Rate limiting / 429 errors | Increase the `time.sleep()` delay in the script |
| Captions not found | Normal — many Shorts have no subtitles; the script falls back to STT |

---

## Dependencies

| Package | Purpose |
|---|---|
| `yt-dlp` | Fetch channel video list + download audio for STT |
| `youtube-transcript-api` | Extract captions/subtitles |
| `pandas` | Build and export CSV |
| `requests` | Download thumbnail images |
| `SpeechRecognition` | Google speech-to-text (fallback) |
| `pydub` | Audio format conversion for STT |
| `ffmpeg` (system) | Audio decoding backend for pydub |
