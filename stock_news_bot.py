"""Telegram bot that forwards new Finnhub articles about a stock watchlist."""

import html
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from flask import Flask

FINNHUB_URL = "https://finnhub.io/api/v1"
TELEGRAM_URL = "https://api.telegram.org"
REQUIRED_VARIABLES = ("FINNHUB_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
SECRET_VARIABLES = ("FINNHUB_API_KEY", "TELEGRAM_BOT_TOKEN")

DEFAULT_WATCHLIST = [
    "MSFT", "ORCL", "META", "GOOGL", "APLD", "UUUU",
    "ABAT", "LAES", "BBAI", "OPXS", "SRFM", "ALAB",
]
DEFAULT_KEYWORDS = [
    "artificial intelligence", "AI", "machine learning", "deep learning",
    "neural network", "LLM", "generative AI", "ChatGPT", "OpenAI", "Sam Altman",
    "Gemini", "Anthropic", "Claude", "BigBear.ai", "Energy Fuels", "Richtech Robotics",
    "semiconductor", "chip", "GPU", "TPU", "NVIDIA", "processor", "AI accelerator",
    "data center", "cloud computing", "AI infrastructure",
    "space", "satellite", "rocket", "SpaceX", "aerospace",
    "robotics", "robot", "autonomous", "automation",
]

# Finnhub documents these categories: general, forex, crypto, merger.
GENERAL_NEWS_CATEGORY = "general"

MAX_REMEMBERED_ARTICLES = 5000
MAX_HEADLINE = 300
MAX_SUMMARY = 300
SEND_ATTEMPTS = 3
MAX_RETRY_WAIT = 60  # seconds

logger = logging.getLogger(__name__)

# Render expects a web service to listen on $PORT.
app = Flask(__name__)


@app.route("/")
def home():
    return {
        "status": "running",
        "bot": "Stock News Telegram Bot",
        "message": "Bot is active and monitoring stocks!",
    }


@app.route("/health")
def health():
    return {"status": "healthy"}, 200


def run_flask():
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def redact(text):
    """Remove API credentials; requests includes full URLs in its error messages."""
    text = str(text)
    for name in SECRET_VARIABLES:
        secret = os.getenv(name)
        if secret:
            text = text.replace(secret, "***").replace(quote(secret, safe=""), "***")
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


def setup_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s - %(levelname)s - %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def missing_variables():
    return [name for name in REQUIRED_VARIABLES if not os.getenv(name)]


def env_list(name, default):
    """Read a comma-separated variable; unset or empty means the default list."""
    values = [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]
    return values or list(default)


def compile_keywords(keywords):
    """Match whole words, ignoring case and allowing a plural or possessive ending."""
    alternatives = "|".join(re.escape(keyword.strip()) for keyword in keywords)
    return re.compile(rf"(?<!\w)(?:{alternatives})(?:['’]?s)?(?!\w)", re.IGNORECASE)


def shorten(text, limit):
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


class MessageRejected(Exception):
    """Telegram refused this particular message; sending it again would not help."""


class TelegramUnavailable(Exception):
    """Nothing can be delivered at the moment (network, rate limit or configuration)."""


class StockNewsBot:
    def __init__(self):
        self.finnhub_api_key = os.getenv("FINNHUB_API_KEY")
        self.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
        self.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID")

        self.stocks = [symbol.upper() for symbol in env_list("WATCHLIST", DEFAULT_WATCHLIST)]
        self.keyword_pattern = compile_keywords(env_list("KEYWORDS", DEFAULT_KEYWORDS))
        self.state_file = os.getenv("SENT_ARTICLES_FILE") or "sent_articles.json"

        # Handled article ids, oldest first (a dict keeps insertion order, a set does not).
        self.sent_articles = {}
        # Without a history every article of the last day would look new, so older
        # ones are skipped. This is the normal case on hosts with a temporary disk.
        self.ignore_before = 0
        if not self.load_sent_articles():
            lookback = float(os.getenv("COLD_START_LOOKBACK_MINUTES") or 60)
            self.ignore_before = time.time() - lookback * 60

    # --- Article history ------------------------------------------------------

    def load_sent_articles(self):
        """Load handled article ids; return whether a history was found."""
        try:
            with open(self.state_file) as f:
                self.sent_articles = dict.fromkeys(json.load(f))
        except FileNotFoundError:
            return False
        except (OSError, ValueError, TypeError) as e:
            logger.error(f"Could not read {self.state_file}: {e}")
            return False
        logger.info(f"Loaded {len(self.sent_articles)} previously sent articles")
        return True

    def save_sent_articles(self):
        """Save the most recent ids, replacing the file in one step."""
        self.sent_articles = dict.fromkeys(list(self.sent_articles)[-MAX_REMEMBERED_ARTICLES:])
        temporary = f"{self.state_file}.tmp"
        try:
            with open(temporary, "w") as f:
                json.dump(list(self.sent_articles), f)
            os.replace(temporary, self.state_file)
        except OSError as e:
            logger.error(f"Could not save {self.state_file}: {e}")

    # --- Finnhub --------------------------------------------------------------

    def finnhub_news(self, path, **params):
        response = requests.get(
            f"{FINNHUB_URL}/{path}",
            params={**params, "token": self.finnhub_api_key},
            timeout=10,
        )
        response.raise_for_status()
        articles = response.json()
        if not isinstance(articles, list):
            raise ValueError("unexpected response from Finnhub")
        return articles

    def fetch_stock_news(self, symbol):
        """Fetch yesterday's and today's news for one stock."""
        today = datetime.now(timezone.utc).date()
        try:
            return self.finnhub_news(
                "company-news",
                symbol=symbol,
                **{"from": str(today - timedelta(days=1)), "to": str(today)},
            )
        except (requests.RequestException, ValueError) as e:
            logger.error(f"Error fetching news for {symbol}: {e}")
            return []

    def fetch_general_news(self):
        try:
            return self.finnhub_news("news", category=GENERAL_NEWS_CATEGORY)
        except (requests.RequestException, ValueError) as e:
            logger.error(f"Error fetching general news: {e}")
            return []

    # --- Telegram -------------------------------------------------------------

    def telegram_call(self, method, **data):
        return requests.post(
            f"{TELEGRAM_URL}/bot{self.telegram_bot_token}/{method}", data=data, timeout=10
        )

    def send_telegram_message(self, message):
        """Send an HTML message, retrying temporary failures.

        Raises MessageRejected or TelegramUnavailable.
        """
        reason = "no attempt made"
        for attempt in range(1, SEND_ATTEMPTS + 1):
            wait = 2**attempt
            try:
                response = self.telegram_call(
                    "sendMessage",
                    chat_id=self.telegram_chat_id,
                    text=message,
                    parse_mode="HTML",
                )
            except requests.RequestException as e:
                reason = str(e)
            else:
                if response.ok:
                    return
                try:
                    error = response.json()
                except ValueError:
                    error = {}
                description = error.get("description", "")
                reason = f"HTTP {response.status_code} {description}"
                if response.status_code == 429:
                    wait = error.get("parameters", {}).get("retry_after", wait)
                elif response.status_code == 400 and "chat" not in description.lower():
                    raise MessageRejected(reason)
                elif response.status_code < 500:
                    raise TelegramUnavailable(reason)  # wrong token, chat id or permissions
            if attempt == SEND_ATTEMPTS or wait > MAX_RETRY_WAIT:
                break
            time.sleep(wait)
        raise TelegramUnavailable(reason)

    # --- Articles -------------------------------------------------------------

    def is_relevant(self, article):
        text = f"{article.get('headline') or ''} {article.get('summary') or ''}"
        return self.keyword_pattern.search(text) is not None

    def format_message(self, article, stock=None):
        """Format an article as Telegram HTML, well below the 4096 character limit."""

        def clean(key, limit):
            # Some feeds already contain entities such as &amp;, so decode before escaping.
            text = " ".join(html.unescape(article.get(key) or "").split())
            return html.escape(shorten(text, limit))

        title = f"Stock: {html.escape(stock)}" if stock else "Market News"
        parts = [f"🚨 <b>{title}</b>", f"<b>{clean('headline', MAX_HEADLINE) or 'No headline'}</b>"]
        summary = clean("summary", MAX_SUMMARY)
        if summary:
            parts.append(summary)
        details = f"📰 Source: {clean('source', 100) or 'Unknown'}"
        if article.get("datetime"):
            published = datetime.fromtimestamp(article["datetime"], timezone.utc)
            details += f"\n🕐 {published:%Y-%m-%d %H:%M} UTC"
        parts.append(details)
        if article.get("url"):
            parts.append(f'🔗 <a href="{html.escape(article["url"])}">Read more</a>')
        return "\n\n".join(parts)

    def process_articles(self, articles, stock=None):
        """Send new articles, oldest first, and return how many were sent.

        An article is remembered once it is sent, rejected by Telegram or skipped as
        too old. If Telegram is unavailable it is not, so the next cycle retries it.
        """
        sent = 0
        try:
            for article in sorted(articles, key=lambda a: a.get("datetime") or 0):
                article_id = article.get("id") or article.get("url")
                if not article_id or article_id in self.sent_articles:
                    continue
                if not stock and not self.is_relevant(article):
                    continue
                if 0 < (article.get("datetime") or 0) < self.ignore_before:
                    self.sent_articles[article_id] = None
                    continue

                headline = shorten(article.get("headline") or "Unknown", 50)
                try:
                    self.send_telegram_message(self.format_message(article, stock))
                except MessageRejected as e:
                    logger.error(f"Telegram rejected '{headline}', skipping it: {e}")
                else:
                    sent += 1
                    logger.info(f"Sent article: {headline}")
                    time.sleep(1)  # Telegram allows about one message per second per chat
                self.sent_articles[article_id] = None
        finally:
            self.save_sent_articles()
        return sent

    # --- Main loop ------------------------------------------------------------

    def run_once(self):
        """Run one news check and return the number of articles sent."""
        logger.info("Starting news check cycle...")
        total = 0
        try:
            for stock in self.stocks:
                total += self.process_articles(self.fetch_stock_news(stock), stock)
                time.sleep(1)  # stay well within Finnhub's rate limit
            total += self.process_articles(self.fetch_general_news())
        except TelegramUnavailable as e:
            logger.error(f"Telegram unavailable, will retry in the next cycle: {e}")
        logger.info("Cycle complete")
        return total

    def run(self, interval_minutes=5):
        """Check for news until interrupted."""
        logger.info(f"Monitoring {', '.join(self.stocks)} every {interval_minutes:g} minutes")
        try:
            self.send_telegram_message(
                "🤖 <b>Stock News Bot Started!</b>\n\n"
                f"📊 Monitoring: {html.escape(', '.join(self.stocks))}\n"
                f"⏱ Check interval: {interval_minutes:g} minutes"
            )
        except (MessageRejected, TelegramUnavailable) as e:
            logger.error(f"Could not send the startup message: {e}")

        while True:
            try:
                self.run_once()
                time.sleep(interval_minutes * 60)
            except KeyboardInterrupt:
                logger.info("Bot stopped by user")
                break
            except Exception:
                logger.exception("Error in main loop")
                time.sleep(60)


def main():
    load_dotenv()
    setup_logging()
    missing = missing_variables()
    if missing:
        sys.exit(f"Missing environment variables: {', '.join(missing)}")
    try:
        interval = float(os.getenv("CHECK_INTERVAL_MINUTES") or 5)
        if not 1 <= interval < 1440:
            raise ValueError
    except ValueError:
        sys.exit("CHECK_INTERVAL_MINUTES must be a number from 1 to 1439")

    bot = StockNewsBot()
    threading.Thread(target=run_flask, daemon=True).start()
    bot.run(interval_minutes=interval)


if __name__ == "__main__":
    main()
