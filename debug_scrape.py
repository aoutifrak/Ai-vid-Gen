"""Test account creation end-to-end using the actual pipeline code."""
import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)-8s] %(name)s: %(message)s")

from pipeline.botasaurus_adapter import botasaurus_create_account

if __name__ == "__main__":
    print("Starting account creation test...")
    result = botasaurus_create_account()
    if result:
        print(f"\nSUCCESS: {result['email']}")
        print(f"  Password: {result['password'][:8]}...")
        print(f"  Cookies: {len(result.get('cookies', []))}")
    else:
        print("\nFAILED: No result returned")
