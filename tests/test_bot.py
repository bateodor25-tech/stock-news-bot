import json
import logging
import time

import pytest
import requests

import check_config
import stock_news_bot
from stock_news_bot import MessageRejected, RedactingFormatter, StockNewsBot, TelegramUnavailable

FINNHUB_KEY = "finnhub-secret"
BOT_TOKEN = "123456:telegram-secret"


def reply(status=200, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body if body is not None else {"ok": True}).encode()
    return response


class Network:
    """Replaces requests.get and requests.post; no test reaches the internet."""

    def __init__(self):
        self.posts = []
        self.replies = []  # queued Telegram replies or exceptions, then success
        self.news = {}  # Finnhub symbol (or None for general news) -> articles
        self.sleeps = []

    def get(self, url, params, timeout):
        self.last_get = (url, params)
        return reply(body=self.news.get(params.get("symbol"), []))

    def post(self, url, data, timeout):
        self.posts.append((url, data))
        result = self.replies.pop(0) if self.replies else reply()
        if isinstance(result, Exception):
            raise result
        return result

    @property
    def texts(self):
        return [data["text"] for _, data in self.posts]


@pytest.fixture
def network(monkeypatch, tmp_path):
    fake = Network()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(stock_news_bot.time, "sleep", fake.sleeps.append)
    monkeypatch.chdir(tmp_path)
    for name in ("WATCHLIST", "KEYWORDS", "SENT_ARTICLES_FILE", "COLD_START_LOOKBACK_MINUTES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FINNHUB_API_KEY", FINNHUB_KEY)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    return fake


@pytest.fixture
def bot(network):
    return StockNewsBot()


def article(number=1, **fields):
    return {
        "id": number,
        "headline": f"Headline {number}",
        "url": f"https://example.com/{number}",
        "source": "Example",
        "datetime": int(time.time()) + number,
        **fields,
    }


# --- Keywords and configuration ------------------------------------------------


@pytest.mark.parametrize(
    "headline, expected",
    [
        ("CEO said airline fares will rise in Spain", False),
        ("Office workspace demand falls", False),
        ("Anthropic raises funds", True),  # the old keyword had a leading space
        ("New AI model released", True),
        ("Chips and GPUs are in short supply", True),
        ("OpenAI's new product", True),
        ("BigBear.ai wins a contract", True),
        ("BigBearXai", False),
    ],
)
def test_keywords_match_whole_words(bot, headline, expected):
    assert bot.is_relevant({"headline": headline, "summary": None}) is expected


def test_watchlist_and_keywords_from_environment(network, monkeypatch):
    monkeypatch.setenv("WATCHLIST", "aapl, tsla,")
    monkeypatch.setenv("KEYWORDS", "oil")
    bot = StockNewsBot()
    assert bot.stocks == ["AAPL", "TSLA"]
    assert bot.is_relevant({"headline": "Oil prices"})
    assert not bot.is_relevant({"headline": "AI"})


def test_general_news_uses_a_documented_category(bot, network):
    bot.fetch_general_news()
    assert network.last_get[1]["category"] in {"general", "forex", "crypto", "merger"}


# --- History -------------------------------------------------------------------


def test_newest_articles_are_remembered(bot, monkeypatch):
    monkeypatch.setattr(stock_news_bot, "MAX_REMEMBERED_ARTICLES", 100)
    ids = [f"https://example.com/{i}" for i in range(300)]
    bot.sent_articles = dict.fromkeys(ids)
    bot.save_sent_articles()
    assert list(StockNewsBot().sent_articles) == ids[-100:]


def test_article_is_sent_once_even_after_restart(bot, network):
    assert bot.process_articles([article()], "MSFT") == 1
    assert bot.process_articles([article()], "MSFT") == 0
    assert StockNewsBot().process_articles([article()], "MSFT") == 0
    assert len(network.posts) == 1


def test_first_start_skips_old_articles(bot, network):
    old = article(1, datetime=int(time.time()) - 6 * 3600)
    assert bot.process_articles([article(2), old], "MSFT") == 1
    assert "Headline 2" in network.texts[0]
    assert StockNewsBot().process_articles([old], "MSFT") == 0  # skipped for good


def test_corrupt_history_is_treated_as_missing(network):
    with open("sent_articles.json", "w") as f:
        f.write("{broken")
    assert StockNewsBot().ignore_before > 0


# --- Messages ------------------------------------------------------------------


def test_message_is_escaped(bot):
    message = bot.format_message(
        article(
            headline="AT&amp;T <b>P/E < 5",
            summary=None,
            url="https://example.com/?a=1&b='2\"",
            datetime=0,
        ),
        "T",
    )
    assert "<b>AT&amp;T &lt;b&gt;P/E &lt; 5</b>" in message
    assert 'href="https://example.com/?a=1&amp;b=&#x27;2&quot;"' in message
    assert "1970" not in message


def test_message_length_and_utc_time(bot):
    message = bot.format_message(article(headline="<" * 9000, summary="&" * 9000, datetime=3600))
    assert "1970-01-01 01:00 UTC" in message
    assert message.count("&lt;") == 300 and message.count("&amp;") == 300


# --- Delivery ------------------------------------------------------------------


def test_rate_limit_waits_as_told_and_retries(bot, network):
    network.replies = [reply(429, {"parameters": {"retry_after": 7}})]
    bot.send_telegram_message("x")
    assert network.sleeps == [7] and len(network.posts) == 2


def test_temporary_failures_are_retried_then_reported(bot, network):
    network.replies = [requests.ConnectionError(), reply(502, {})]
    bot.send_telegram_message("x")
    network.replies = [reply(500, {})] * 3
    with pytest.raises(TelegramUnavailable):
        bot.send_telegram_message("x")


def test_unavailable_telegram_ends_the_cycle_and_keeps_the_articles(bot, network):
    network.news = {"MSFT": [article(1), article(2)]}
    network.replies = [reply(400, {"description": "Bad Request: chat not found"})]
    assert bot.run_once() == 0
    assert len(network.posts) == 1
    assert bot.run_once() == 2


def test_rejected_article_is_skipped_for_good(bot, network):
    network.replies = [reply(400, {"description": "Bad Request: can't parse entities"})]
    assert bot.process_articles([article(1), article(2)], "MSFT") == 1
    assert bot.process_articles([article(1), article(2)], "MSFT") == 0
    with pytest.raises(MessageRejected):
        network.replies = [reply(400, {"description": "Bad Request: can't parse entities"})]
        bot.send_telegram_message("x")


def test_unexpected_finnhub_payload_is_ignored(bot, network):
    network.news = {"MSFT": {"error": "limit reached"}}
    assert bot.fetch_stock_news("MSFT") == []


# --- Credentials ---------------------------------------------------------------


def test_credentials_are_removed_from_logs(network):
    try:
        raise requests.ConnectionError(f"url: /bot{BOT_TOKEN}/x?token={FINNHUB_KEY}")
    except requests.ConnectionError:
        import sys

        record = logging.LogRecord("x", 40, "", 0, "failed", None, sys.exc_info())
    text = RedactingFormatter("%(message)s").format(record)
    assert "secret" not in text and "/bot***/x?token=***" in text


def test_main_stops_when_a_variable_is_missing(network, monkeypatch):
    monkeypatch.setattr(stock_news_bot, "load_dotenv", lambda: None)
    monkeypatch.delenv("FINNHUB_API_KEY")
    with pytest.raises(SystemExit, match="FINNHUB_API_KEY"):
        stock_news_bot.main()


def test_check_config_sends_only_on_request(network, monkeypatch, capsys):
    monkeypatch.setattr(check_config, "load_dotenv", lambda: None)
    assert check_config.main([]) == 0
    assert not any("sendMessage" in url for url, _ in network.posts)
    assert check_config.main(["--send"]) == 0
    assert "sendMessage" in network.posts[-1][0]

    network.replies = [requests.ConnectionError(f"/bot{BOT_TOKEN}/getMe")]
    assert check_config.main([]) == 1
    assert "secret" not in capsys.readouterr().out


def test_health_endpoint():
    assert stock_news_bot.app.test_client().get("/health").status_code == 200
