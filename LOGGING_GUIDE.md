# Comprehensive Logging Guide

## Overview
The Arena video generation pipeline now includes detailed step-by-step logging for account creation, login, validation, and rotation. This document explains what logs you'll see and how to interpret them.

## Log Prefixes

All logs use a standardized `[LABEL]` prefix for easy filtering:

| Prefix | Purpose | What to Look For |
|--------|---------|------------------|
| `[CREATE]` | Account creation flow | 7 detailed steps, email polling, redirects |
| `[LOGIN]` | Login API requests | Baseline, POST, cookies parsing |
| `[VALIDATE]` | Cookie validation & retries | Attempt counter, 401 errors, user ID |
| `[ACCOUNT]` | Account rotation logic | Selection, cooldowns, availability |
| `[MANAGER]` | Manager-level operations | Creation wrapper, success summary |
| `[REFRESH]` | Cookie refresh attempts | Refresh requests and results |

## Account Creation Flow

When creating a new account, you'll see logs like:

```
[CREATE] ===== Starting headless account creation =====
[CREATE] Step 1: Creating temporary email inbox...
[CREATE] ✓ Inbox created: arena1234567890@nemobaby.store
[CREATE] Step 2: Sending signup request with magic link...
[CREATE] Step 3: Waiting for verification email (timeout: 120s)...
[CREATE] Polling inbox (attempt 1, elapsed ~0s)...
[CREATE] Polling inbox (attempt 2, elapsed ~5s)...
[CREATE] ✓ Verification email received
[CREATE] Step 4: Extracting verification link from email...
[CREATE] ✓ Link extracted: https://arena.ai/auth/set-password\?token\=xxx
[CREATE] Step 5: Extracting token and setting password...
[CREATE] ✓ Password set successfully for arena1234567890@nemobaby.store
[CREATE] Step 6: Waiting 8s for account backend provisioning...
[CREATE] Provisioning wait: 1/8s
[CREATE] Provisioning wait: 2/8s
...
[CREATE] Step 7: Attempting login to retrieve cookies...
[LOGIN] Starting headless login for arena1234567890@nemobaby.store
[LOGIN] Headless login success for arena1234567890@nemobaby.store
[LOGIN] Returning 2 auth cookies
[CREATE] ===== Account creation complete! =====
[CREATE] Email: arena1234567890@nemobaby.store | Cookies: 2
```

### Where creation can fail

If creation fails, look for:
- **Email step**: `No verification email received after 120s` → Check email provider
- **Link step**: `Magic link did not redirect to set-password` → URL redirect issue
- **Token step**: `No token in set-password URL` → Token extraction failed
- **Password step**: `Set password failed` with status code → API rejected
- **Login step**: `Login failed` or `Headless login success` → Login issue
- **Validation step**: `401 Unauthorized` after login → Timing issue

## Login & Validation Flow

```
[LOGIN] Starting headless login for arena1234567890@nemobaby.store
[LOGIN] Establishing baseline cookies from https://arena.ai
[LOGIN] POST /nextjs-api/sign-in/email with email=arena1234567890@nemobaby.store
[LOGIN] Response status: 200
[LOGIN] Headless login success for arena1234567890@nemobaby.store
[LOGIN] Parsed 5 cookies total
[LOGIN] Filtered to 2 auth cookies
[LOGIN] Returning 2 auth cookies

[VALIDATE] Starting account validation with 2 cookies
[VALIDATE] Validation attempt 1/5
[VALIDATE] GET /api/me
[VALIDATE] /api/me response status: 200
[VALIDATE] ✓ Account validated! User ID: user_xyz123
```

### Retry Pattern

If validation fails, you'll see retries:

```
[VALIDATE] Validation attempt 1/5
[VALIDATE] /api/me response status: 401
[VALIDATE] 401 Unauthorized (attempt 1/5) — retrying in 3s: {"message":"User not found"}
[VALIDATE] Validation attempt 2/5
[VALIDATE] /api/me response status: 200
[VALIDATE] ✓ Account validated! User ID: user_xyz123
```

This is normal! New accounts have a backend propagation delay of 5-10 seconds.

## Account Selection & Rotation

```
[ACCOUNT] === Selecting account for next video (limit: 2/10 accounts) ===
[ACCOUNT] Checking 2 accounts for availability...
[ACCOUNT] arena_001: available=True, remaining_cooldown=0s, has_cookies=True
[ACCOUNT] arena_002: available=False, remaining_cooldown=43200s, has_cookies=True
[ACCOUNT] ✓ Using account arena_001 (cooldown expired)
```

## Manager-Level Operations

```
[MANAGER] === Creating Arena account arena_001 (headless) ===
[MANAGER] Calling _create_account_headless()...
[MANAGER] ✓ _create_account_headless() returned successfully
[MANAGER] Validating cookies for arena_001...
[MANAGER] ✓ Cookies validated successfully
[MANAGER] ===== Account arena_001 created successfully ===== (2 cookies, email=arena1234567890@nemobaby.store)
```

## How to Monitor Logs

### View all logs
```bash
tail -f pipeline.log
```

### Filter by component
```bash
# See only account creation logs
tail -f pipeline.log | grep "\[CREATE\]"

# See only validation retries
tail -f pipeline.log | grep "\[VALIDATE\]"

# See only account selection
tail -f pipeline.log | grep "\[ACCOUNT\]"
```

### Follow errors only
```bash
tail -f pipeline.log | grep -E "\[ERROR\]|\[WARNING\]|✗"
```

### Compare logs side-by-side
```bash
# Terminal 1: Run pipeline
python main.py > pipeline.log 2>&1

# Terminal 2: Watch account creation steps
watch -n 1 "grep '\[CREATE\]\|\[VALIDATE\]' pipeline.log | tail -20"
```

## Troubleshooting

### Account creation stuck at email polling
```
[CREATE] Step 3: Waiting for verification email (timeout: 120s)...
[CREATE] Polling inbox (attempt 1, elapsed ~0s)...
[CREATE] Polling inbox (attempt 2, elapsed ~5s)...
[CREATE] Polling inbox (attempt 3, elapsed ~10s)...
... (continues for 120s)
[CREATE] No verification email received after 120s
```

**Solutions:**
- Check email provider (mail.tm) is accessible
- Check temp mail domain is not blocked
- Arena may be rate-limiting signup attempts

### Validation stuck in 401 retry loop
```
[VALIDATE] Validation attempt 1/5
[VALIDATE] /api/me response status: 401
[VALIDATE] 401 Unauthorized (attempt 1/5) — retrying in 3s
[VALIDATE] Validation attempt 2/5
[VALIDATE] /api/me response status: 401
[VALIDATE] 401 Unauthorized (attempt 2/5) — retrying in 3s
... (continues through 5 attempts)
[VALIDATE] 401 after 5 attempts (giving up)
```

**Normal behavior:** This sometimes happens on fresh accounts. The 8-second wait + 5 retry attempts should handle it. If it keeps happening:
- Check network/proxy connectivity
- Arena API may be rejecting the account
- Check cookies are being set correctly

### Account numbers repeating
Check MEMORY_CHANGES.md—this was fixed to prevent `arena_001` from repeating.

If you still see it, compare the logs:
```bash
grep "\[MANAGER\] ===" pipeline.log | head
```

Should show: `arena_001`, `arena_002`, `arena_003`, etc. (no repeats)

## Log Levels

During normal operation:
- **INFO** = Key steps and outcomes (Step 1, 2, 3..., Success, Error)
- **DEBUG** = Detailed request/response info (POST details, retry counts)
- **WARNING** = Unexpected but recoverable (skipped validation, token fallback)
- **ERROR** = Failures that need attention (email never received, login failed)

To increase logging verbosity, set `LOGLEVEL=DEBUG` before running:
```bash
LOGLEVEL=DEBUG python main.py
```

Or modify the logger in the code:
```python
logger.setLevel(logging.DEBUG)  # Instead of INFO
```

## Example: Quick Log Analysis

```bash
# Count account creations
grep "\[CREATE\] ==== Account" pipeline.log | wc -l

# Show failed creations
grep "\[MANAGER\] ====" pipeline.log | grep -v "successfully"

# Show slowest email waits
grep "\[CREATE\] Verification email" pipeline.log

# Show validation attempts that needed retries
grep "\[VALIDATE\] Validation attempt [2-5]" pipeline.log
```

## Summary

The comprehensive logging provides:
✓ Real-time visibility into account creation
✓ Clear indicator of where failures occur
✓ Retry tracking for transient failures
✓ Account rotation decisions and availability
✓ Easy filtering by component with `[LABEL]` prefixes

Run your pipeline and monitor the logs to see all steps in action!
