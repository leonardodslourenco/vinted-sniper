# Vinted Sniper

Discord bot and CLI tool for monitoring `Vinted.pt` and catching listings priced well below normal second-hand market value.

Instead of relying on static max-price caps per category, it tracks specific high-demand SKUs (e.g., Mobile Workstations and Gaming Laptops in `data/targets.json`), samples current listings on Vinted to build a dynamic P25 / median market baseline, and only alerts when a listing clears both a discount threshold and a minimum net margin after buyer fees and estimated shipping.

## How it works

1. **Market baseline (`calibrate`)**: fetches active listings for each configured target, filters out broken items, locked/BIOS-password devices, empty boxes, replicas, placeholders, and non-liquid sizes, trims IQR outliers, and saves the P25 and median of `total_price` into SQLite. Steady-state 6-hour refreshes recompute locally from accumulated SQLite samples with zero extra HTTP calls.
2. **Stage 1 (shared catalog fan-out)**: groups enabled targets that share `(catalog_id, brand_id)` into a single `/catalog` poll (`order=newest_first`), fans out listings in memory across all matching targets, skips already-seen IDs, and prioritizes candidates by highest net margin.
3. **Stage 2 (verify-first detail check)**: for prioritized candidates, fetches `/items/<id>` (with a short TTL cache across overlapping targets) to check availability (`can_buy`, not reserved/hidden/out-of-stock), runs multilingual defect/lock/replica filters on the full description, pulls seller reputation, and sends an actionable Discord alert with feedback buttons.

## Project layout

- `vinted_sniper/config.py`: environment config loader
- `vinted_sniper/cli.py`: CLI entry point (`calibrate`, `dry-run`, `sync-targets`, `targets`, `run-bot`)
- `vinted_sniper/core/`: data models, Vinted catalog autocomplete index & exclusion presets, multilingual filters, P25 baseline and margin/risk math
- `vinted_sniper/scraper/`: `curl_cffi` HTTP client (pacing, `Retry-After`, exponential 429 backoff) and HTML/JSON parsers
- `vinted_sniper/storage/`: async SQLite persistence (`aiosqlite`, WAL mode, write lock, auto-pruning)
- `vinted_sniper/engine/`: 2-stage scan pipeline, shared catalog fan-out, detail cache, and baseline calibration
- `vinted_sniper/bot/`: Discord bot with slash commands, autocomplete, pagination, and interactive deal embeds
- `data/targets.json`: default target definitions (9 laptop SKUs across Mobile Workstations & Gaming Laptops)
- `data/vinted_catalogs.json`: Vinted.pt catalog tree used for Discord `/watch_add` autocomplete and validation

## Setup

Python 3.14+ is required.

1. Copy `.env.example` to `.env` and fill in your values (when inviting your Discord bot, grant both **`bot`** and **`applications.commands`** OAuth2 scopes plus Send Messages / Embed Links permissions):

```env
DISCORD_TOKEN=your_discord_bot_token_here
GUILD_ID=your_discord_guild_id_here
ALERT_CHANNEL_ID=your_alert_channel_id_here
DB_PATH=data/vinted_sniper.db
```

2. Create a virtual environment and install the package (with dev tools):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## Usage

Inspect or sync `data/targets.json` into SQLite (preserves `seen_items`, baselines, and alerts):

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper sync-targets
.\.venv\Scripts\python.exe -m vinted_sniper targets
```

Calibrate baselines against live Vinted.pt listings:

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper calibrate
.\.venv\Scripts\python.exe -m vinted_sniper calibrate --target laptop_dell_precision
```

Run a dry-run scan in the terminal without Discord (add `--near-misses` to inspect closest rejected deals):

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper dry-run --near-misses
```

Start the Discord bot:

```powershell
.\.venv\Scripts\python.exe -m vinted_sniper run-bot
```

*(Once installed with `pip install -e .`, you can also invoke `.\.venv\Scripts\vinted-sniper.exe` directly.)*

### Discord Slash Commands

- **Monitoring & Diagnostics:** `/status`, `/diagnose`, `/baseline`, `/scan`
- **Target Management (with autocomplete):** `/watch_list`, `/watch_inspect`, `/watch_add`, `/watch_edit`, `/watch_toggle`, `/watch_remove`
- **Operations & Alerts (Manage Server):** `/set_channel`, `/pause`, `/resume`, `/snooze`, `/alert_config`

## Lint and tests

```powershell
.\.venv\Scripts\python.exe -m ruff check vinted_sniper tests
.\.venv\Scripts\python.exe -m pytest -v
```
