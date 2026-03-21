#!/usr/bin/env python3
"""
example_api_usage.py — Example usage of the new API-based video generation.

This script demonstrates how to use the GrokAPIClient directly in your own code,
including the new progress callback feature for real-time status updates.
"""

import sys
import logging
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from pipeline.grok_api_client import GrokAPIClient
from pipeline.account_manager import AccountManager
from pipeline.config import PROJECT_ROOT

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)


def example_basic_usage():
    """Example 1: Basic video generation with API client."""
    print("\n" + "="*80)
    print("Example 1: Basic API Usage")
    print("="*80)

    # Load account cookies
    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    current_account = account_mgr.get_current_account()

    if not current_account:
        print("Error: No accounts found. Run: python main.py --auth")
        return

    # Create API client
    client = GrokAPIClient(
        cookies=current_account.cookies,
        timeout=300,
    )

    # Generate a video
    result = client.generate_clip(
        prompt_text="A beautiful sunset over the ocean with waves",
        output_path=PROJECT_ROOT / "output" / "sunset_video.mp4",
    )

    if result.success:
        print(f"✅ Video generated: {result.video_path}")
        print(f"   Generation time: {result.generation_time:.1f}s")
    else:
        print(f"❌ Failed: {result.error}")


def example_with_progress_callback():
    """Example 2: Using progress callbacks for real-time updates."""
    print("\n" + "="*80)
    print("Example 2: Video Generation with Progress Callback")
    print("="*80)

    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    current_account = account_mgr.get_current_account()

    if not current_account:
        print("Error: No accounts found. Run: python main.py --auth")
        return

    # Create API client
    client = GrokAPIClient(cookies=current_account.cookies)

    # Define progress callback
    def on_progress(status: str, progress: float):
        """Called during generation to report progress."""
        bar_length = 40
        filled = int(bar_length * progress)
        bar = "█" * filled + "░" * (bar_length - filled)
        print(f"\r[{bar}] {progress*100:.1f}% - {status}", end="", flush=True)

    print("Generating video with real-time progress updates:")
    result = client.generate_clip(
        prompt_text="A cat playing with a ball in slow motion",
        output_path=PROJECT_ROOT / "output" / "cat_video.mp4",
        progress_callback=on_progress,
    )
    print()  # New line after progress bar

    if result.success:
        print(f"✅ Video generated: {result.video_path}")
    else:
        print(f"❌ Failed: {result.error}")


def example_with_reference_frames():
    """Example 3: Using reference frames for continuity."""
    print("\n" + "="*80)
    print("Example 3: Video Generation with Reference Frames")
    print("="*80)

    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    current_account = account_mgr.get_current_account()

    if not current_account:
        print("Error: No accounts found. Run: python main.py --auth")
        return

    client = GrokAPIClient(cookies=current_account.cookies)

    # Reference frames from previous video
    reference_frames = [
        str(PROJECT_ROOT / "data" / "frames" / "scene_1" / "frame_001.jpg"),
    ]

    result = client.generate_clip(
        prompt_text="Continue the previous scene with a dolphin jumping",
        output_path=PROJECT_ROOT / "output" / "dolphin_video.mp4",
        reference_frames=reference_frames,
    )

    if result.success:
        print(f"✅ Video generated with continuity: {result.video_path}")
    else:
        print(f"❌ Failed: {result.error}")


def example_account_rotation():
    """Example 4: Handling rate limits with account rotation."""
    print("\n" + "="*80)
    print("Example 4: Account Rotation on Rate Limit")
    print("="*80)

    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    print(f"Total accounts: {account_mgr.account_count()}")

    client = GrokAPIClient(cookies=account_mgr.get_current_account().cookies)

    prompts = [
        "A cat playing with a ball",
        "A dog running in a park",
        "A bird flying in the sky",
    ]

    for i, prompt in enumerate(prompts):
        print(f"\nGenerating video {i+1}/{len(prompts)}: {prompt}")

        result = client.generate_clip(
            prompt_text=prompt,
            output_path=PROJECT_ROOT / "output" / f"video_{i+1}.mp4",
        )

        if result.rate_limited:
            print("⚠️  Rate limited! Rotating accounts...")

            # Mark account as rate-limited
            account_mgr.mark_rate_limited()

            # Get next available account
            next_account = account_mgr.get_current_account()
            if next_account:
                print(f"   Switched to account: {next_account.name}")
                client.update_cookies(next_account.cookies)

                # Retry
                result = client.generate_clip(
                    prompt_text=prompt,
                    output_path=PROJECT_ROOT / "output" / f"video_{i+1}.mp4",
                )

        if result.success:
            print(f"✅ Video {i+1} generated successfully")
        else:
            print(f"❌ Video {i+1} failed: {result.error}")


def example_custom_configuration():
    """Example 4: Custom API client configuration."""
    print("\n" + "="*80)
    print("Example 4: Custom Configuration")
    print("="*80)

    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    current_account = account_mgr.get_current_account()

    if not current_account:
        print("Error: No accounts found. Run: python main.py --auth")
        return

    # Custom configuration
    client = GrokAPIClient(
        cookies=current_account.cookies,
        grok_url="https://grok.com",
        api_base="https://api.grok.com",
        timeout=600,           # 10 minutes timeout
        max_retries=5,         # More retries
        poll_interval=3,       # Check status every 3 seconds
        download_dir=str(PROJECT_ROOT / "my_custom_videos"),
    )

    result = client.generate_clip(
        prompt_text="An epic cinematic shot of a spaceship launch",
        output_path=PROJECT_ROOT / "my_custom_videos" / "spaceship.mp4",
        clip_duration=10.0,  # 10 second clip
    )

    if result.success:
        print(f"✅ Custom video generated: {result.video_path}")
    else:
        print(f"❌ Failed: {result.error}")


def example_error_handling():
    """Example 5: Proper error handling."""
    print("\n" + "="*80)
    print("Example 5: Error Handling")
    print("="*80)

    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    current_account = account_mgr.get_current_account()

    if not current_account:
        print("Error: No accounts found. Run: python main.py --auth")
        return

    client = GrokAPIClient(cookies=current_account.cookies)

    result = client.generate_clip(
        prompt_text="A test video for error handling",
        output_path=PROJECT_ROOT / "output" / "test_error.mp4",
    )

    # Check all possible outcomes
    if result.success:
        print(f"✅ Success! Video: {result.video_path}")
        print(f"   Duration: {result.duration}s")
        print(f"   Generation time: {result.generation_time:.1f}s")

    elif result.rate_limited:
        print("⚠️  Rate Limited!")
        print("   Solutions:")
        print("   1. Rotate to another account")
        print("   2. Wait for cooldown (10 minutes)")
        print("   3. Create more accounts: python main.py --auto-create-accounts 5")

    elif "404" in result.error:
        print("❌ API endpoints not found!")
        print("   The API structure may have changed.")
        print("   Fallback to browser mode: python main.py (without --use-api)")

    elif "401" in result.error or "403" in result.error:
        print("❌ Authentication failed!")
        print("   Solutions:")
        print("   1. Re-authenticate: python main.py --auth")
        print("   2. Create new account: python main.py --auto-create-accounts 1")

    elif "timeout" in result.error.lower():
        print("❌ Generation timed out!")
        print("   Solutions:")
        print("   1. Increase timeout in config.json")
        print("   2. Try a simpler prompt")

    else:
        print(f"❌ Error: {result.error}")


def main():
    """Run all examples."""
    print("\n" + "="*80)
    print("Grok API Client - Usage Examples")
    print("="*80)
    print("\nThese examples demonstrate how to use the new API-based video generation,")
    print("including the new progress callback feature for real-time status updates.")
    print("\nMake sure you have accounts configured before running these examples.")
    print("\nTo set up accounts:")
    print("  python main.py --auth                        (manual authentication)")
    print("  python main.py --auto-create-accounts 5      (auto-create with temp mail)")
    print("\n")

    # Run examples
    try:
        # Example 1: Basic usage
        example_basic_usage()

        # Example 2: Progress callback (NEW!)
        example_with_progress_callback()

        # Example 3: Reference frames (commented out as it needs existing frames)
        # example_with_reference_frames()

        # Example 4: Account rotation (commented out to avoid rate limiting in demo)
        # example_account_rotation()

        # Example 5: Custom configuration
        example_custom_configuration()

        # Example 6: Error handling
        example_error_handling()

    except KeyboardInterrupt:
        print("\n\nExamples interrupted by user.")
    except Exception as e:
        print(f"\n\n❌ Error running examples: {e}")
        import traceback
        traceback.print_exc()

    print("\n" + "="*80)
    print("Examples completed!")
    print("="*80)
    print("\nFor more information, see:")
    print("  - docs/GROK_API_CLIENT.md (detailed API documentation)")
    print("  - docs/API_UPDATE.md (migration guide)")
    print("  - test_api_client.py (simple test script)")


if __name__ == "__main__":
    main()
