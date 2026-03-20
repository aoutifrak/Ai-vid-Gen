#!/usr/bin/env python3
"""
test_api_client.py — Quick test for GrokAPIClient functionality.

This script validates the API client without running the full pipeline.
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
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)


def test_api_client():
    """Test the GrokAPIClient with a simple prompt."""

    logger.info("="*80)
    logger.info("Testing GrokAPIClient")
    logger.info("="*80)

    # Load account cookies
    account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    current_account = account_mgr.get_current_account()

    if not current_account or not current_account.cookies:
        logger.error("No Grok accounts found!")
        logger.error("Please create accounts first:")
        logger.error("  python main.py --auto-create-accounts 1")
        logger.error("Or authenticate manually:")
        logger.error("  python main.py --auth")
        return False

    logger.info("Using account: %s", current_account.name)
    logger.info("Cookies: %d items", len(current_account.cookies))

    # Create API client
    client = GrokAPIClient(
        cookies=current_account.cookies,
        timeout=60,  # Short timeout for testing
    )

    # Test connection
    logger.info("Testing API connection...")
    if client.test_connection():
        logger.info("✅ API connection successful!")
    else:
        logger.warning("⚠️  API connection test failed (may not indicate actual failure)")

    # Test generation (with a simple prompt)
    logger.info("\nAttempting test video generation...")
    logger.info("Prompt: 'A simple test video of a cat'")

    output_path = PROJECT_ROOT / "data" / "temp_clips" / "test_api_output.mp4"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    result = client.generate_clip(
        prompt_text="A simple test video of a cat",
        output_path=output_path,
    )

    logger.info("\n" + "="*80)
    logger.info("Test Result:")
    logger.info("="*80)
    logger.info("Success: %s", result.success)
    logger.info("Video path: %s", result.video_path)
    logger.info("Error: %s", result.error or "None")
    logger.info("Generation time: %.1fs", result.generation_time)
    logger.info("Rate limited: %s", result.rate_limited)

    if result.success:
        logger.info("\n✅ API client test PASSED!")
        logger.info("Video saved to: %s", result.video_path)
        if Path(result.video_path).exists():
            size_mb = Path(result.video_path).stat().st_size / (1024 * 1024)
            logger.info("Video size: %.2f MB", size_mb)
        return True
    else:
        logger.error("\n❌ API client test FAILED!")
        logger.error("Reason: %s", result.error)

        if result.rate_limited:
            logger.error("\nRate limited! Try:")
            logger.error("  - Creating more accounts: python main.py --auto-create-accounts 5")
            logger.error("  - Waiting 10 minutes for cooldown")
        elif "404" in result.error:
            logger.error("\nAPI endpoints not found! The API structure may have changed.")
            logger.error("Fallback to browser mode: python main.py (without --use-api)")
        elif "401" in result.error or "403" in result.error:
            logger.error("\nAuthentication failed! Try:")
            logger.error("  - Re-authenticate: python main.py --auth")
            logger.error("  - Create fresh account: python main.py --auto-create-accounts 1")

        return False


if __name__ == "__main__":
    success = test_api_client()
    sys.exit(0 if success else 1)
