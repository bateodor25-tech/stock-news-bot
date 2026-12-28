# Stock News Telegram Bot

A small Python bot that checks [Finnhub](https://finnhub.io) every few minutes and
sends new articles to a Telegram chat. It forwards

- all company news for the stocks on a watchlist, and
- general market news that mentions one of a list of keywords.

Each article is sent as a short message with headline, summary, source, time (UTC) and
link. Articles already sent are remembered in a JSON file.

## Setup

You need Python 3.10 or newer and three values:

1. **Finnhub API key**: register at <https://finnhub.io> and copy the key from the
   dashboard.
2. **Telegram bot token**: send `/newbot` to `@BotFather` and follow the prompts.
3. **Telegram chat ID**: send `/start` to `@userinfobot` to see your ID. Then open your
   own bot and send it `/start`; bots cannot write to you before that.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # fill in the three values
python check_config.py        # checks the credentials, sends nothing
python check_config.py --send # also sends a test message
python stock_news_bot.py
```

## Configuration

Set these as environment variables or in `.env`. Never commit `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `FINNHUB_API_KEY` | required | Finnhub API key |
| `TELEGRAM_BOT_TOKEN` | required | Token from `@BotFather` |
| `TELEGRAM_CHAT_ID` | required | Chat that receives the messages |
| `WATCHLIST` | `DEFAULT_WATCHLIST` in `stock_news_bot.py` | Comma-separated symbols |
| `KEYWORDS` | `DEFAULT_KEYWORDS` in `stock_news_bot.py` | Comma-separated words or phrases for general news |
| `CHECK_INTERVAL_MINUTES` | `5` | Pause between checks |
| `SENT_ARTICLES_FILE` | `sent_articles.json` | Where handled article ids are stored |
| `COLD_START_LOOKBACK_MINUTES` | `60` | Without a stored history, articles older than this at startup are skipped |
| `PORT` | `10000` | Port of the status page |

Keywords match whole words regardless of case, including plural and possessive endings:
`chip` matches "chips" but not "chipotle", and `AI` does not match "said".

## Deploy on Render

1. Fork or push the repository to GitHub, then choose **New > Web Service** on
   <https://render.com> and select it.
2. Build command: `pip install -r requirements.txt`.
   Start command: `python stock_news_bot.py`.
3. Add the three required variables under **Environment** and create the service. The bot
   sends a message when it starts.

The bot also serves `/` and `/health`, because Render expects a web service to listen on
a port. `/health` only says that the process is running.

Two properties of the free plan matter:

- A service without incoming requests for 15 minutes is suspended. An uptime monitor
  that requests `/health` every few minutes prevents this; a paid instance does not
  sleep.
- The disk is temporary, so the list of sent articles is lost at every restart or
  deployment. `COLD_START_LOOKBACK_MINUTES` then limits repeated messages. To keep the
  list, attach a persistent disk and point `SENT_ARTICLES_FILE` to it.

## Behaviour on errors

- Rate limits (HTTP 429), server errors and network failures from Telegram are retried up
  to three times, respecting the waiting time Telegram asks for.
- If Telegram stays unavailable, the check ends and unsent articles are tried again in the
  next one. An article that Telegram rejects as invalid is logged and skipped.
- The API key and the bot token are removed from log output.

If no messages arrive, run `python check_config.py` and read the logs. On quiet days
there may simply be no matching news.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests replace all network access and never contact Finnhub or Telegram.

## Limitations

- Company news covers yesterday and today (UTC). After a longer interruption older
  articles are not sent.
- If a request to Telegram times out after the message was delivered, the retry sends it
  a second time.
- One process serves one chat. News coverage depends on your Finnhub plan.

The messages are forwarded news, not investment advice.

## License

MIT
