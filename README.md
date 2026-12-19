# Uzbekistan train ticket tracker

A Telegram bot that watches the Uzbekistan Railways ticket site for seats on a selected route and date. Searches normally run every 2 minutes. Users can purchase faster tracking (every 60 seconds by default, see `FAST_INTERVAL_SECONDS`) with Telegram Stars: 10 Stars for 1 day or 100 Stars for 30 days. Purchases stack, and a configured administrator can also manually enable faster checks.

## Start

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Install Python 3.9 or later. No Python packages are required.
3. Save a file named `.env` in this directory containing `TELEGRAM_BOT_TOKEN=your_new_token` and `ADMIN_USER_IDS=123456789`. Restrict access to that file. Alternatively, set the variables in your shell:

   ```sh
   export TELEGRAM_BOT_TOKEN='paste-your-token-here'
   export ADMIN_USER_IDS='123456789'
   python3 bot.py
   ```

   Replace the example ID with the developer's numeric Telegram ID. To find it, start the bot and send `/myid`, then restart with that ID in `ADMIN_USER_IDS`. Several IDs can be separated with commas. Never commit or share the token. If using `.env`, run `python3 bot.py` from this directory; environment variables take precedence over the file.
4. Open your bot on Telegram, send `/start`, select your departure and arrival stations, and choose or type the date. Keep the process running continuously on a server or computer; it does not run when the process or computer is stopped.

On `/start`, choose Uzbek, Russian or English. The choice is saved and can be changed later with `/language`.

Configured admins and the Telegram accounts `@usmanov_saidakbar`, `@doksbroo`, `@ODlLJONOV`, `@AbdulboriyZokirov` and `@shakhri16` receive free fast tracking (`FREE_FAST_USERNAMES` in `bot.py`). Each account needs to send the bot a message, such as `/start`, for it to recognize the account. Telegram usernames can change; numeric admin IDs in `ADMIN_USER_IDS` are more reliable.

For Docker, set `TELEGRAM_BOT_TOKEN` and `ADMIN_USER_IDS` in your shell and run `docker compose up -d --build`. The included volume persists subscriptions across restarts. Run only one copy of the bot per token and database.

## Channel

The bot posts to [@chiptabor_channel](https://t.me/chiptabor_channel) (`ALERT_CHANNEL`) and users must join it (`REQUIRED_CHANNEL`) before they can use the bot. **Add the bot to the channel as an administrator with permission to post**; Telegram only lets admins post and check who is a member. If the membership check fails (for example the bot is not an admin yet) users are let through and the log says why.

- **What is posted:** a post when seats newly appear on a train on any route and date: a train that was sold out gets seats, or a new train appears. The first time the bot sees a route it only remembers what is available, so a start or restart never floods the channel. The state is kept in SQLite.
- **Which routes:** every route a user watches (no extra requests) plus a background scan of every station pair for today and the next days (`CHANNEL_SCAN_DAYS`, default 2). The scan uses only budget the users' watches leave over, and at most half of it, so it never slows users down. Pairs with no trains at all on every scanned date are skipped for 24 hours.
- **How fast:** the scan may use half of the budget users leave free: at most 0.5 searches/min on one IP at the default budget. It starts with the busiest pairs (Toshkent first). The first round covers 272 station pairs × 2 days, which takes many hours on one IP; later rounds skip pairs with no trains. Each extra IP adds capacity; with one IP, treat the channel mostly as a feed of the routes users watch.
- **Join gate:** `/start`, `/language`, `/myid` and `/paysupport` work for everyone; other commands and buttons show a join button and an "I joined" button. Admins are exempt. Payments are never blocked. Existing watches keep alerting users who have not joined; the gate applies when they next use the bot.

## Use

- `/new` creates a watch; `/list` lists watches and provides buttons to stop them.
- `/premium` shows the Stars purchase options. `/paysupport` links to [@usmanov_saidakbar](https://t.me/usmanov_saidakbar) for payment support; `/myid` shows the numeric ID to share with the developer.
- `/notifications` lets users choose every check result or ticket alerts only. Errors are reported in both modes. Every-result mode is the default.
- `/cancel` cancels the current route selection; `/help` shows the main menu.
- An administrator sends `/grant USER_ID` to enable fast tracking for all that user's watches, or `/revoke USER_ID` to remove that manual grant. Paid time remains active until it expires. The user must have started the bot before Telegram can deliver a message to them.

Watches are stored in SQLite and removed after the travel date in Tashkent time. The bot alerts when a train first has seats or becomes available again after being sold out. Existing availability is sent on the first successful check. It links to the railway site for booking; it does not buy tickets. Station buttons cover major stations, with codes in `STATIONS` in `bot.py` if you need to add more.

Successful Stars transactions and access expiry are saved in SQLite. Back up the database and its WAL files consistently, and retain Telegram payment records for support and refunds. Payments are real when using a production bot; before selling, create a separate test account and bot in [Telegram's test environment](https://core.telegram.org/bots/features#dedicated-test-environment), set `TELEGRAM_TEST_MODE=1`, and use a separate test database and token. Refunds must be handled by the operator using Telegram's `refundStarPayment` API; this project does not automate refunds or remove paid access after a refund. The operator is responsible for payment support and handling any disputes.

## Railway request limits

The railway site blocks an IP that sends too many requests. The block is silent: connections from that IP simply time out, for every page. Measured on 2026-12-19 from one home IP: 1 search/min for 10 min and 2/min for 10 min were fine; 3/min got the IP blocked after about 7 minutes (52 requests in 27 minutes). The bot is built to stay under that limit instead of working around it:

- **One search per route per interval.** A search result is shared by every user watching the same route and date. Another watcher reuses it while it is younger than half their own interval, so a route costs one request per interval however many users watch it, and a new watch on a busy route costs nothing.
- **A fixed request budget.** Each IP sends at most `RAILWAY_MAX_PER_MIN` searches a minute (default 1), evenly spaced. Opening a new session counts as 3 requests. When there are more routes than the budget allows, intervals stretch automatically; paid routes go first, then whichever route has waited longest. Waiting for the budget never sends users an error.
- **Back-off on blocks.** A timeout, a dropped connection or HTTP 403/429 counts as a block: that IP pauses for 10 minutes (the measured ban lasts 4–8 minutes), doubling on each repeat block, up to an hour, or longer if the site sends `Retry-After`, and its budget drops 20%. Each hour without a block raises it 10% back towards the setting. An error for one route (an odd answer, a 5xx) only delays that route. Users get an error message only when no IP can search.
- **Several IPs (optional).** `RAILWAY_PROXIES` adds more outgoing IPs, each with its own budget, session and block state. A search blocked on one IP is retried on another straight away.

Budget arithmetic: with `D` different routes and `B` searches/minute per IP, each route can be checked about every `60 × D / B` seconds. Paid routes need `D_paid ≤ B × FAST_INTERVAL_SECONDS / 60` per IP to keep their interval. At the default 1/min on one IP that means **one** paid route at full speed; every extra IP (see the phone below) adds one more. The site uses an undocumented interface and may change or restrict access; intervals are targets, not a guarantee.

### Finding your IP's limit

Stop the bot, then run `python3 tools/probe_limit.py` on the machine that runs it. It searches one route at 60, 30, 20, 15 and 10-second gaps (10 minutes each), stops at the first block, and then measures how long the block lasts. Set `RAILWAY_MAX_PER_MIN` safely below the rate that got blocked.

### A phone as a second IP (free)

An Android phone on Uzbek mobile data gives a second IP the site accepts (foreign IPs, including Tor, are dropped).

1. On the phone: turn Wi-Fi off, install [Tailscale](https://tailscale.com/) and an HTTP proxy app (for example "Every Proxy"), and start an **HTTP** proxy on port 8080. The bot uses only the Python standard library, so SOCKS proxies are not supported.
2. Join the phone and the bot's server to the same tailnet. Note the phone's Tailscale IP (`100.x.y.z`).
3. Set `RAILWAY_PROXIES=direct,http://100.x.y.z:8080` and restart. Each search uses about 10 KB of mobile data.

Toggling airplane mode on the phone gives it a new carrier IP if that lane gets blocked.

## Configuration

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Required BotFather token. |
| `ADMIN_USER_IDS` | Comma-separated numeric IDs allowed to grant/revoke faster checks. |
| `DATABASE_PATH` | SQLite path, default `tickets.sqlite3`. |
| `LOG_LEVEL` | Python logging level, default `INFO`. |
| `TELEGRAM_TEST_MODE` | Set to `1` for Telegram's separate test Bot API; use a test bot token and database. |
| `RAILWAY_MAX_PER_MIN` | Railway searches per minute per IP, default `1`. Set it below the rate `tools/probe_limit.py` found. |
| `FAST_INTERVAL_SECONDS` | Paid check interval, 5 to 120 seconds, default `60`. The bot's texts show this number. |
| `ALERT_CHANNEL` | Channel for seat posts, default `@chiptabor_channel`. Set it empty to turn posts and the scan off. |
| `REQUIRED_CHANNEL` | Channel users must join, as `@username`, default `@chiptabor_channel`. Set it empty to drop the requirement. |
| `CHANNEL_SCAN_DAYS` | Days the all-route scan covers, default `2`; `0` turns the scan off (watched routes still post). |
| `CHANNEL_LANGUAGE` | Language of channel posts: `uz` (default), `ru` or `en`. |
| `RAILWAY_PROXIES` | Comma-separated outgoing IPs: `direct` and/or `http://host:port` (optionally `http://user:pass@host:port`). Default `direct`. |

## Tests

```sh
python3 -m unittest discover -s tests -v
```
