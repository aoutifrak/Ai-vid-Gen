# Grok API Client for Video Generation

This module provides direct API access to Grok's video generation capabilities using HTTP requests instead of browser automation. This approach is **faster**, **more reliable**, and **easier to scale** than the browser-based method.

## Features

- **Cookie-based authentication** using saved account credentials
- **Automatic account rotation** on rate limits
- **Request/response polling** for video completion
- **Multi-method video download** with fallback support
- **Full integration** with existing pipeline and account management

## Usage

### Command-line Flag

Use the `--use-api` flag to enable API mode:

```bash
# Use API client instead of browser automation
python main.py --use-api

# Combine with other flags
python main.py --use-api --prompt my_prompt.json
```

### Configuration File

Enable API mode globally in `config.json`:

```json
{
  "use_api": true,
  "grok_url": "https://grok.com",
  "grok_api_base": "https://api.grok.com",
  "poll_interval": 5,
  "generation_timeout": 300
}
```

## How It Works

### 1. Authentication

The API client uses cookies from saved Grok accounts. Make sure you have accounts configured:

```bash
# Create accounts with temp mail
python main.py --auto-create-accounts 5

# Or manually authenticate
python main.py --auth
```

### 2. Video Generation Flow

```
1. Submit generation request → POST to /api/imagine/generate
   └─ Payload: { prompt, model, mode: "video" }

2. Poll for completion → GET /api/imagine/status/{job_id}
   └─ Check status every poll_interval seconds

3. Download video → GET {video_url}
   └─ Save to temp_clips directory
```

### 3. Account Rotation

When rate-limited (HTTP 429):
1. Mark current account as rate-limited
2. Rotate to next available account
3. Update session cookies
4. Retry generation request

## Comparison: API vs Browser

| Feature | API Client | Browser Automation |
|---------|-----------|-------------------|
| Speed | ⚡ Fast (~2-3s overhead) | 🐌 Slow (~10-15s browser startup) |
| Reliability | ✅ Stable HTTP requests | ⚠️ DOM changes break selectors |
| Resource Usage | 💚 Low (no browser) | 🔴 High (Chrome process) |
| Scalability | ✅ Easy (parallel requests) | ⚠️ Limited (one browser) |
| Debugging | ✅ Clear HTTP logs | ⚠️ Complex browser state |
| Setup | ✅ Just cookies needed | ⚠️ Chrome + CDP + Playwright |

## API Endpoints

The client tries multiple endpoint patterns to handle API changes:

### Generation Endpoints
- `https://api.grok.com/v1/imagine/generate`
- `https://api.grok.com/v1/video/generate`
- `https://grok.com/api/imagine/generate`
- `https://grok.com/api/video/generate`

### Status Endpoints
- `https://api.grok.com/v1/imagine/status/{job_id}`
- `https://api.grok.com/v1/video/status/{job_id}`
- `https://grok.com/api/imagine/status/{job_id}`
- `https://grok.com/api/video/status/{job_id}`

## Error Handling

### Rate Limiting (HTTP 429)
```python
# Automatic account rotation
if result.rate_limited:
    account_mgr.mark_rate_limited()
    next_account = account_mgr.get_current_account()
    generator.update_cookies(next_account.cookies)
```

### Server Errors (5xx)
- Automatic retry with exponential backoff
- Up to `max_retries` attempts (default: 3)

### Timeout
- Generation times out after `generation_timeout` seconds (default: 300)
- Returns error result with detailed message

## Configuration Options

| Option | Default | Description |
|--------|---------|-------------|
| `use_api` | `false` | Enable API mode globally |
| `grok_api_base` | `https://api.grok.com` | API base URL |
| `poll_interval` | `5` | Seconds between status checks |
| `generation_timeout` | `300` | Max seconds to wait for video |
| `max_retries` | `3` | Retry attempts on server errors |

## Troubleshooting

### Authentication Fails
- Ensure cookies are valid and not expired
- Re-authenticate: `python main.py --auth`
- Create fresh accounts: `python main.py --auto-create-accounts 1`

### API Endpoints Not Found (404)
- The API structure may have changed
- Fall back to browser mode: `python main.py` (without `--use-api`)
- Check logs for attempted endpoints

### Rate Limiting
- Add more accounts: `python main.py --auto-create-accounts 5`
- Accounts rotate automatically with 10-minute cooldown

## Implementation Details

### Session Management
```python
class GrokAPIClient:
    def __init__(self, cookies: List[dict]):
        self.session = requests.Session()
        self._apply_cookies(cookies)
        self.session.headers.update({
            "User-Agent": "...",
            "Origin": "https://grok.com",
            "Referer": "https://grok.com/imagine",
        })
```

### Cookie Format
```python
{
    "name": "sso",
    "value": "...",
    "domain": ".grok.com",
    "path": "/",
    "sameSite": "None",
    "secure": true
}
```

### Reference Frames
Reference frames for continuity are base64-encoded and included in the request:

```python
payload = {
    "prompt": "...",
    "model": "grok-3",
    "mode": "video",
    "reference_images": ["base64_encoded_image..."]
}
```

## Advantages Over Browser Automation

1. **No Browser Management**: No Chrome processes, CDP ports, or profile directories
2. **Faster Startup**: Instant request vs 10-15s browser launch
3. **Better Logging**: Clear HTTP request/response logs
4. **Easy Debugging**: Inspect requests with standard tools (curl, Postman)
5. **Containerization**: Works in minimal Docker containers
6. **Parallel Execution**: Run multiple clients simultaneously
7. **Lower Memory**: ~50MB vs ~500MB for Chrome

## Future Improvements

- [ ] WebSocket support for real-time progress
- [ ] Batch generation API (multiple clips in one request)
- [ ] Streaming video download for large files
- [ ] Automatic API endpoint discovery
- [ ] Response caching to avoid duplicate generations
- [ ] GraphQL support if Grok migrates to GraphQL

## See Also

- `pipeline/chrome_video_generator.py` - Browser automation implementation
- `pipeline/account_manager.py` - Account rotation logic
- `pipeline/veo3_client.py` - Similar API client for Google Veo 3
