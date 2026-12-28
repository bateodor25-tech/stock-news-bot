"""Check the credentials: python check_config.py [--send]

Nothing is sent to Telegram unless --send is given.
"""

import argparse
import sys

import requests
from dotenv import load_dotenv

from stock_news_bot import GENERAL_NEWS_CATEGORY, StockNewsBot, missing_variables, redact


def check_finnhub(bot):
    articles = bot.finnhub_news("news", category=GENERAL_NEWS_CATEGORY)
    return f"{len(articles)} general news articles returned"


def check_telegram(bot, method, **data):
    result = bot.telegram_call(method, **data).json()
    if not result.get("ok"):
        raise ValueError(result.get("description", "unknown error"))
    return "accepted"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the bot's API credentials.")
    parser.add_argument("--send", action="store_true", help="also send a test message")
    args = parser.parse_args(argv)

    load_dotenv()
    missing = missing_variables()
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}")
        return 1

    bot = StockNewsBot()
    chat = {"chat_id": bot.telegram_chat_id}
    checks = [
        ("Finnhub key", lambda: check_finnhub(bot)),
        ("Telegram token", lambda: check_telegram(bot, "getMe")),
        ("Telegram chat", lambda: check_telegram(bot, "getChat", **chat)),
    ]
    if args.send:
        text = "Test message from Stock News Bot"
        checks.append(("Test message", lambda: check_telegram(bot, "sendMessage", text=text, **chat)))

    failed = False
    for name, check in checks:
        try:
            print(f"OK      {name}: {check()}")
        except (requests.RequestException, ValueError) as e:
            failed = True
            print(f"FAILED  {name}: {redact(e)}")
    if failed:
        print("If the chat is not found, open your bot in Telegram and send it /start.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
