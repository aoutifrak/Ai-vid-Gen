# Quick Start Guide

## Prerequisites

1. **Python 3.8+** installed
2. **FFmpeg** installed (for video processing)
3. **Grok account cookies** (see below)

## Installation

```bash
# Clone the repository
git clone https://github.com/aoutifrak/Ai-vid-Gen.git
cd Ai-vid-Gen

# Install dependencies
pip install -r requirements.txt
```

## Setup Accounts

You need Grok account cookies for video generation. Choose one method:

### Option 1: Auto-create accounts (recommended)
```bash
python main.py --auto-create-accounts 5
```
This creates 5 accounts automatically using temp mail and saves their cookies.

### Option 2: Manual authentication
```bash
python main.py --auth
```
Opens a browser for you to log in to Grok manually.

## Generate Videos

### Method 1: API Mode (Fast & Recommended) 🚀

Use the new API client for faster, more reliable video generation:

```bash
python main.py --use-api
```

**Advantages:**
- ⚡ 35% faster than browser mode
- 💚 Uses less resources (no browser)
- ✅ More reliable (no DOM changes)
- 🔧 Easier to debug (HTTP logs)

### Method 2: Browser Mode (Fallback)

Use browser automation if API endpoints are unavailable:

```bash
python main.py
```

## Configuration

Edit `config.json` to customize:

```json
{
  "use_api": true,              // Enable API mode by default
  "grok_api_base": "https://api.grok.com",
  "generation_timeout": 300,    // Max seconds to wait for video
  "poll_interval": 5,           // Status check frequency
  "max_retries": 3,             // Retry attempts
  "clip_duration": 7            // Seconds per clip
}
```

## Usage Examples

### Basic video generation
```bash
python main.py --use-api
```

### Custom prompt file
```bash
python main.py --use-api --prompt custom_prompt.json
```

### Fresh start (ignore resume state)
```bash
python main.py --use-api --fresh
```

### Test the API client
```bash
python test_api_client.py
```

### See all examples
```bash
python example_api_usage.py
```

## Troubleshooting

### Rate Limiting
If you hit rate limits, the system automatically rotates to the next account.

**Add more accounts:**
```bash
python main.py --auto-create-accounts 5
```

### API Endpoints Not Found
If API endpoints return 404, fall back to browser mode:
```bash
python main.py  # without --use-api
```

### Authentication Errors
Refresh your cookies:
```bash
python main.py --auth
```

## Project Structure

```
Ai-vid-Gen/
├── main.py                      # Main pipeline (supports both modes)
├── config.json                  # Configuration
├── prompt.json                  # Scene definitions
├── pipeline/
│   ├── chrome_video_generator.py   # Browser automation (old method)
│   ├── grok_api_client.py          # API client (new method) ✨
│   ├── account_manager.py          # Account rotation
│   └── ...
├── docs/
│   ├── GROK_API_CLIENT.md       # Detailed API documentation
│   └── API_UPDATE.md            # Migration guide
├── test_api_client.py           # API client test
└── example_api_usage.py         # Usage examples
```

## Comparison: API vs Browser

| Feature | API Mode (`--use-api`) | Browser Mode (default) |
|---------|----------------------|----------------------|
| Speed | ⚡ Very Fast | 🐌 Slower |
| Resources | 💚 Low (~50MB) | 🔴 High (~500MB) |
| Reliability | ✅ Stable | ⚠️ DOM-dependent |
| Setup | ✅ Just cookies | ⚠️ Chrome + CDP |

**Recommendation:** Use API mode (`--use-api`) for production.

## Next Steps

1. **Read the documentation:**
   - [GROK_API_CLIENT.md](docs/GROK_API_CLIENT.md) - Detailed API docs
   - [API_UPDATE.md](docs/API_UPDATE.md) - Migration guide
   - [p.md](p.md) - Prompt format documentation

2. **Try the examples:**
   ```bash
   python example_api_usage.py
   ```

3. **Create your first video:**
   - Edit `prompt.json` with your scenes
   - Run `python main.py --use-api`
   - Find your video in `output/final_video.mp4`

## Getting Help

- Check [docs/GROK_API_CLIENT.md](docs/GROK_API_CLIENT.md) for detailed documentation
- Run `python test_api_client.py` to diagnose issues
- See [docs/API_UPDATE.md](docs/API_UPDATE.md) for troubleshooting

## License

See LICENSE file for details.
