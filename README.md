# Uzbekistan train ticket tracker

A Telegram bot that watches the Uzbekistan Railways ticket site for seats on a selected route and date. Searches normally run every 2 minutes. Users can purchase 10-second tracking with Telegram Stars: 10 Stars for 1 day or 100 Stars for 30 days. Purchases stack, and a configured administrator can also manually enable faster checks.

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

Configured admins and the Telegram accounts `@usmanov_saidakbar` and `@doksbroo` receive free 10-second tracking. Each account needs to send the bot a message, such as `/start`, for it to recognize the account. Telegram usernames can change; numeric admin IDs in `ADMIN_USER_IDS` are more reliable.

For Docker, set `TELEGRAM_BOT_TOKEN` and `ADMIN_USER_IDS` in your shell and run `docker compose up -d --build`. The included volume persists subscriptions across restarts. Run only one copy of the bot per token and database.

## Use

- `/new` creates a watch; `/list` lists watches and provides buttons to stop them.
- `/premium` shows the Stars purchase options. `/paysupport` links to [@usmanov_saidakbar](https://t.me/usmanov_saidakbar) for payment support; `/myid` shows the numeric ID to share with the developer.
- `/notifications` lets users choose every check result or ticket alerts only. Errors are reported in both modes. Every-result mode is the default.
- `/cancel` cancels the current route selection; `/help` shows the main menu.
- An administrator sends `/grant USER_ID` to enable 10-second tracking for all that user's watches, or `/revoke USER_ID` to remove that manual grant. Paid time remains active until it expires. The user must have started the bot before Telegram can deliver a message to them.

Watches are stored in SQLite and removed after the travel date in Tashkent time. The bot alerts when a train first has seats or becomes available again after being sold out. Existing availability is sent on the first successful check. It links to the railway site for booking; it does not buy tickets. Station buttons cover major stations, with codes in `STATIONS` in `bot.py` if you need to add more.

Successful Stars transactions and access expiry are saved in SQLite. Back up the database and its WAL files consistently, and retain Telegram payment records for support and refunds. Payments are real when using a production bot; before selling, create a separate test account and bot in [Telegram's test environment](https://core.telegram.org/bots/features#dedicated-test-environment), set `TELEGRAM_TEST_MODE=1`, and use a separate test database and token. Refunds must be handled by the operator using Telegram's `refundStarPayment` API; this project does not automate refunds or remove paid access after a refund. The operator is responsible for payment support and handling any disputes.

Checks for identical searches that are due together share one railway request. Checks are scheduled after the preceding check completes, so the stated intervals are targets, not a guarantee; network delays, heavy load, railway blocks or downtime can make them longer. Failed requests preserve the previous state and retry after five minutes. The site uses an undocumented interface and may change or restrict access. Review the operator's terms and request limits before deploying, especially for 10-second service; a large number of different searches may trigger rate limits.

## Configuration

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Required BotFather token. |
| `ADMIN_USER_IDS` | Comma-separated numeric IDs allowed to grant/revoke faster checks. |
| `DATABASE_PATH` | SQLite path, default `tickets.sqlite3`. |
| `LOG_LEVEL` | Python logging level, default `INFO`. |
| `TELEGRAM_TEST_MODE` | Set to `1` for Telegram's separate test Bot API; use a test bot token and database. |

## Tests

```sh
python3 -m unittest discover -s tests -v
```
