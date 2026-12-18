# Vinted Sniper

Discord bot and CLI tool for monitoring `Vinted.pt` and catching listings priced well below normal second-hand market value.

Instead of relying on static max-price caps per category, it tracks specific high-demand items (consoles, headphones, sports watches, cameras, outdoor jackets), samples current listings on Vinted to build a P25 / median market baseline, and only alerts when a listing clears both a discount threshold and a minimum net margin after fees and estimated shipping.

## How it works

1. **Market baseline (`calibrate`)**: fetches active listings for each configured target, filters out broken items, empty boxes, replicas, placeholders, and non-liquid sizes, trims IQR outliers, and saves the P25 and median of `total_price` (item price + Vinted buyer fee) into SQLite.
2. **Stage 1 (catalog scan)**: polls `/catalog` ordered by `newest_first`, skips already seen IDs, matches the target keywords/size/condition, and checks discount % and estimated net margin against the baseline.
3. **Stage 2 (detail check)**: for listings that pass Stage 1, fetches `/items/<id>` to check availability (`can_buy`, not reserved/hidden), runs the defect/replica filters again on the full description, and pulls seller review count and rating before sending an alert.

## Project layout

- `vinted_sniper/config.py`: environment config loader
- `vinted_sniper/cli.py`: CLI entry point (`calibrate`, `dry-run`, `run-bot`)
- `vinted_sniper/core/`: data models, multilingual filters, P25 baseline and margin/risk math
- `vinted_sniper/scraper/`: `curl_cffi` HTTP client and HTML/JSON parsers for `/catalog` and `/items/<id>`
- `vinted_sniper/storage/`: async SQLite persistence (`aiosqlite`)
- `vinted_sniper/engine/`: 2-stage scan pipeline and baseline calibration
- `vinted_sniper/bot/`: Discord bot with slash commands and deal embeds
- `data/targets.json`: default target definitions (Gaming, Audio/Tech, Wearables, Cameras, Outdoor)
- `data/vinted_catalogs.json`: Vinted.pt catalog ID reference

## Setup

Python 3.14+ is required.

1. Copy `.env.example` to `.env` and fill in your values:

```env
DISCORD_TOKEN=your_discord_bot_token_here
GUILD_ID=your_discord_guild_id_here
ALERT_CHANNEL_ID=your_alert_channel_id_here
DB_PATH=data/vinted_sniper.db
```

2. Create a virtual environment and install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install aiosqlite curl_cffi discord.py python-dotenv pytest pytest-asyncio ruff
```

## Usage

Calibrate baselines against live Vinted.pt listings:

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper calibrate
.\.venv\Scripts\python.exe -m vinted_sniper calibrate --target console_switch_oled
```

Run a dry-run scan in the terminal without Discord:

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper dry-run
```

Start the Discord bot:

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper run-bot
```

Available Discord slash commands: `/status`, `/set_channel`, `/pause`, `/resume`, `/watch_list`, `/watch_toggle`, `/watch_add`, `/baseline`.

## Lint and tests

```powershell
.\.venv\Scripts\python.exe -m ruff check vinted_sniper tests
.\.venv\Scripts\python.exe -m pytest -v
```
