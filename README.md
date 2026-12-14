# Luxury Finder: Telegram bot for Japanese marketplaces

One Telegram bot watches Mercari Japan and Yahoo Auctions for **Louis Vuitton, Chanel, Gucci and Hermès**
**bags** and **sunglasses / glasses**, and posts to one Telegram group with topics:

| Topic | What arrives | When |
|-------|--------------|------|
| 👜 Bags | Each new bag listing: photo, price in ¥ / $ / ₾, link | As soon as it is listed (checked every 60 s) |
| 🕶 Sunglasses | Each new sunglasses or glasses listing | Same |
| ⏰ Tomorrow's auctions | Yahoo auctions ending tomorrow: photo collages of 10 with a numbered list and 🔔 buttons, then a CSV with all of them | Every evening at `AUCTIONS_DIGEST_TIME` (20:00 Tbilisi) |
| Admin | Errors, `/status`, `/test`, `/digest` | On demand |

Pressing 🔔 *n* under an auction list makes the bot mention you in the auctions topic
`REMINDER_MINUTES_BEFORE` (60) minutes before that auction ends.

| Marketplace | How it is read |
|-------------|----------------|
| 🟢 Mercari | Public search page (newest first) in headless Chromium; one search per brand, bag + eyewear categories |
| 🔵 Yahoo Auctions | Public search page (server-rendered HTML); "{brand} バッグ / サングラス / メガネ", newest first |
| 🔴 Xianyu | Not yet. It blocks direct access; planned through a paid Apify scraper with the owner's own token |

## How data is collected, and what that means

Neither marketplace has a public API. This project reads the **public search pages**, as a visitor would:

- It does not call internal APIs directly, forge tokens or log in.
- It does not bypass CAPTCHAs or blocks. On HTTP 403/429 or a CAPTCHA page, that marketplace stops for the cycle
  and backs off for 2, 4, 8 … up to 30 minutes. `/status` shows the state.
- One request at a time, with a pause between searches (`REQUEST_DELAY_SECONDS`).
- Automated access may still go against a marketplace's terms of use. The owner of the deployment accepts that risk.

**Yahoo sorting.** Yahoo's `robots.txt` disallows the sort parameters (`s1=`, `o1=`). The owner chose
`YAHOO_SORT_NEWEST=true` (newest first for the live feed, ending-soonest for tomorrow's list), which ignores that rule.

## Filtering

All of it lives in `config/brands.yaml`, which is reloaded automatically (no restart):

- **Brand:** English, Japanese and full-width spellings. Brand-specific fakes ("シャネル風", "バーキンタイプ") are excluded.
- **Product:** Mercari category, then Yahoo category path, then words in the title. Wallets are dropped,
  except wallet-on-chain bags.
- **Price range:** `price_range_jpy` (now ¥1–70,000, the current price or bid). Leave `min` or `max` empty for no limit.
- **Global exclusions:** boxes, dust bags, straps, name tags or rain covers sold alone, perfume samples, repairs,
  junk / for parts, replicas.

Measured on 14.12.2026 with the ¥1–70,000 range: ~280 new Mercari and ~170 new Yahoo listings an hour,
and ~3,700 Yahoo auctions ending in one day.

## Duplicates

1. Each listing is stored once (unique marketplace + id and URL) and sent once, also across restarts.
2. A listing is marked sent only after Telegram confirms. A send cut off mid-way is marked `uncertain` and not resent.
3. The same item on Mercari and Yahoo is detected by model number, title, price (same currency only)
   and photo hash. Only a confident match (`CROSS_DEDUP_THRESHOLD`) is suppressed.
4. The first scan of each marketplace only remembers what is already for sale. After that,
   listings older than `MAX_LISTING_AGE_MINUTES` (30) are not announced, so a restart does not flood the chat.

## Currency

Official National Bank of Georgia rates (JPY, CNY and USD to GEL), refreshed every `CURRENCY_REFRESH_MINUTES`.
If NBG is unreachable, the last stored rates are used. The bot never invents a rate.

## Setup

### 1. Telegram

1. Create one bot with @BotFather and keep its token.
2. Create a group, enable **Topics**, add topics *Bags*, *Sunglasses*, *Tomorrow's auctions*, *Admin*.
3. Add the bot as an admin (it needs to post and read commands).
4. Start the bot (below) with only `BOT_TOKEN` and `TELEGRAM_ADMIN_IDS`, then send `/where@<bot_username>` in each topic.
   Put the values it answers into `CHAT_BAGS`, `CHAT_SUNGLASSES`, `CHAT_AUCTIONS`, `CHAT_ADMIN`.

### 2. Local run

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
cp .env.example .env    # fill it in
.venv/bin/python -m app.run_all          # bot + Mercari + Yahoo
.venv/bin/python -m app.main bot         # commands and tomorrow's list only, no live feed
```

Never run it locally while the same token runs on Railway: two copies would answer every command twice.

### 3. Railway

1. New project → Deploy from GitHub repo. The `Dockerfile` and `railway.json` are picked up (`python -m app.run_all`).
2. Variables: everything from your `.env`.
3. Add a **Volume** mounted at `/app/data` (the SQLite database: sent listings, reminders, pause state).
4. Deploy, then `/status` in the Admin topic.

## Telegram commands

| Command | Who | What |
|---------|-----|------|
| `/start`, `/help` | anyone | Info, your user ID, the command list |
| `/where` | anyone | This chat's ID and topic ID, for the `CHAT_*` settings |
| `/status` | admins | Each marketplace: last scan, errors, back-off, counts; digest time; exchange rates |
| `/brands`, `/sources` | admins | Monitored brands, products and how each site is read |
| `/pause [mercari\|yahoo]` / `/resume [...]` | admins | Pause or resume one or all marketplaces. Survives restarts |
| `/test` | admins | One sample per product, sent to its topic |
| `/digest` | admins | Build and send tomorrow's auction list now (takes 5–15 min) |

## Tests

```bash
.venv/bin/python -m pytest -q
```

Mocked marketplace data and a fake Telegram bot. They cover brand / product / price filtering, both parsers,
duplicates, topic routing, notification format and retries, currency, tomorrow's list (paging, collages,
captions under 1024 characters, the once-a-day guard) and reminders.

## Project layout

```
app/
  run_all.py               supervisor: bot + one process per marketplace
  main.py                  one role: python -m app.main bot|mercari|yahoo
  bots/                    factory.py (wiring), handlers/admin.py (commands, 🔔 buttons)
  marketplaces/            base.py, mercari.py (Playwright), yahoo_auctions.py (httpx)
  services/                search, filtering, deduplication, monitoring, notifications, currency, auctions
  database/                models.py, repository.py, database.py (SQLite WAL)
  config/                  settings.py (.env), brands.py (brands.yaml loader)
config/brands.yaml         brands, products, price range, exclusions
tests/
```
