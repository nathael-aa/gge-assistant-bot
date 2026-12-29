<p align="center">
    <img src="./assets/images/New_Logo_GGE-Assistant.jpg" alt="GGE Assistant Logo" width="150"/>
</p>

<p align="center">
    <img alt="Python Version" src="https://img.shields.io/badge/python-3.11-blue.svg"/>
    <img alt="Discord.py" src="https://img.shields.io/badge/discord.py-2.7-blue.svg"/>
    <img alt="GGE Tracker API" src="https://img.shields.io/badge/GGE--Tracker-API%20v1-4caf50.svg"/>
    <img alt="Empire-API" src="https://img.shields.io/badge/Empire--API-hosted-339933.svg"/>
    <img alt="Top.gg" src="https://img.shields.io/badge/Top.gg-Webhook-ff3366.svg"/>
    <img alt="Docker" src="https://img.shields.io/badge/docker-GHCR-2496ED.svg?logo=docker"/>
    <img alt="Storage" src="https://img.shields.io/badge/storage-JSON-7c3aed.svg"/>
    <img alt="Telemetry" src="https://img.shields.io/badge/telemetry-ClickHouse%20%2B%20Grafana-FFCC01.svg"/>
    <a href="https://crowdin.com/project/gge-assistant"><img alt="Translate on Crowdin" src="https://img.shields.io/badge/translate-Crowdin-2E3340.svg?logo=crowdin"/></a>
</p>

<p align="center">
<i>A comprehensive Discord bot designed to assist "Goodgame Empire" (GGE) and "Empire: Four Kingdoms" (E4K) players. It provides server tracking, war and fortress radars, event calendars, live rankings and automated alerts, powered by the GGE-Tracker API and live game data.</i>
</p>

---

## 📑 Table of Contents
- [Main Components](#️-main-components)
- [Project Structure](#-project-structure)
- [Features & Commands Reference](#️-features--commands-reference)
- [Installation & Deployment](#-installation--deployment)
- [Telemetry (optional)](#-telemetry-optional)
- [Development](#-development)
- [Architecture Diagram](#️-architecture-diagram)
- [Community Translations](#-community-translations)
- [Contributing & Support](#-contributing)
- [License and Legal Disclaimer](#️-license-and-legal-disclaimer)

---

## 🏗️ Main Components

| Component | Stack | Role |
|---|---|---|
| **Bot Core** | `discord.py` | Slash commands, Discord events and the background loops: radar, fortress and rival scans, Storm Islands alerts, event calendar, offers tracker, Community Hub news, daily server scans. |
| **GGE-Tracker API** | `REST` | Main data source: players, alliances, server map dumps, castles, offers and the list of game servers. |
| **Empire-API** | `REST` | Hosted instance of `danadum/empire-api` (`empire-api.fly.dev`), used for live event rankings straight from the game servers. |
| **GGE Community Hub** | `REST` | Official Goodgame announcements, relayed to the servers that subscribed with `/server-setup`. |
| **Web Server** | `aiohttp.web` | Port 5011 (published as 60011): receives Top.gg upvotes (`POST /dblwebhook`) to grant a 7-day ad-free shield, and answers `GET /` for the Docker healthcheck. |
| **Data Storage** | `JSON` | Local flat files for profiles, server configurations, radars, votes and daily server scans. |
| **Telemetry** | `ClickHouse` + `Grafana` | Optional. Commands, outbound HTTP calls, errors, alerts, scans and a health heartbeat, shown in two Grafana dashboards. |
| **Translations** | `Crowdin` | English is the source language. French, German, Czech and any new language are translated by the community on Crowdin. |
| **Hosting** | `Docker` | Image built by GitHub Actions and published to `ghcr.io/nathael-aa/gge-assistant-bot`, run with Docker Compose. |

## 📂 Project Structure

<!-- TREE-START -->
```text
.
├── assets
│   ├── emojis
│   └── images
├── cogs
│   ├── admin
│   │   ├── __init__.py
│   │   ├── calendar.py
│   │   ├── i18n.py
│   │   ├── maintenance.py
│   │   ├── moderation.py
│   │   └── system.py
│   ├── radar
│   │   ├── __init__.py
│   │   ├── spy.py
│   │   └── views.py
│   ├── aide.py
│   ├── alliances.py
│   ├── calendrier.py
│   ├── cible.py
│   ├── classement.py
│   ├── configuration.py
│   ├── evenements.py
│   ├── faille.py
│   ├── forteresses.py
│   ├── gge_hub_community.py
│   ├── grand_tournoi.py
│   ├── iles_orageuses.py
│   ├── joueurs.py
│   ├── kingdoms_league.py
│   ├── offres.py
│   ├── roue_richesses.py
│   ├── scan_serveurs.py
│   └── soutien.py
├── database
│   ├── grafana
│   │   ├── explorer.json
│   │   └── overview.json
│   └── schema.sql
├── locales
│   ├── cs.json
│   ├── de.json
│   ├── en.json
│   └── fr.json
├── observability
│   ├── __init__.py
│   ├── client.py
│   ├── config.py
│   ├── context.py
│   ├── handler.py
│   ├── http_tracing.py
│   ├── recorders.py
│   └── runtime.py
├── scripts
│   ├── check_emojis.py
│   └── check_locales.py
├── tests
│   ├── test_api_outage_log.py
│   ├── test_autocomplete_log.py
│   ├── test_calendar_year.py
│   ├── test_catalog_diff.py
│   ├── test_clickhouse_buffer.py
│   ├── test_crash_alerts.py
│   ├── test_emojis_sync.py
│   ├── test_event_report_ids.py
│   ├── test_fortress_notified.py
│   ├── test_ggetracker_v26.py
│   ├── test_guild_config.py
│   ├── test_help_coverage.py
│   ├── test_hub_retitled.py
│   ├── test_hub_status.py
│   ├── test_interaction_age.py
│   ├── test_json_transaction.py
│   ├── test_maintenance_alerts.py
│   ├── test_maintenance_plan.py
│   ├── test_offers_dead_channel.py
│   ├── test_radar_filters.py
│   ├── test_radar_keys.py
│   ├── test_radar_purge.py
│   ├── test_registry_sync.py
│   ├── test_rival_alert.py
│   ├── test_scan_partial.py
│   ├── test_scan_save.py
│   ├── test_scan_summary.py
│   ├── test_security_hardening.py
│   ├── test_server_config.py
│   ├── test_soutien.py
│   ├── test_storm_active_alerts.py
│   ├── test_storm_edit_spacing.py
│   ├── test_target_search.py
│   ├── test_view_timeout.py
│   └── test_vote_webhook.py
├── Dockerfile
├── LICENSE
├── README.md
├── SECURITY.md
├── crowdin.yml
├── discord_bot.py
├── docker-compose.yaml
├── emojis.py
├── requirements.in
├── requirements.txt
├── ruff.toml
└── utils.py

13 directories, 91 files
```
<!-- TREE-END -->
*(This section is auto-updated via GitHub Actions)*

The project follows a modular architecture. While some directories are tracked by Git, others are generated automatically at runtime:

**Tracked by Git:**
- **`.github/`**: CI/CD workflows (lint, tests, dependency audit, Docker image), the README tree updater and the Dependabot configuration.
- **`cogs/`**: All feature modules, with the `admin/` (owner commands) and `radar/` (war radar) sub-packages and standalone cogs such as `forteresses.py`, `iles_orageuses.py`, `calendrier.py` and `classement.py`.
- **`database/`**: The ClickHouse schema (`schema.sql`) and the Grafana dashboards (`grafana/overview.json`, `grafana/explorer.json`).
- **`observability/`**: Telemetry client: batched ClickHouse inserts, HTTP tracing, log handler and heartbeat.
- **`locales/`**: English (`en.json`, the source) plus French (`fr.json`), German (`de.json`) and Czech (`cs.json`), synchronized through Crowdin.
- **`scripts/`** and **`tests/`**: The locale checker and the unit tests run by the CI.

**Locally Generated (Ignored by Git):**
- **`data/`**: The data store: `configs/` (user profiles, server configurations, game server cache), `joueurs/` (radars, votes, fortress sessions), `serveurs/` (calendar, Community Hub, offers, Storm Islands alerts), `admins/` (bans, maintenance, watch list, contact messages) and `server_scans/` (daily dumps of every game server).
- **`.env`**: Discord token, API keys and webhook URLs (see [Environment variables](#environment-variables)).
- **`logs/`**: Daily rotating logs (`discord_bot.log`) written by a `TimedRotatingFileHandler`.

## ⌨️ Features & Commands Reference

GGE Assistant provides a vast array of slash commands designed to track, analyze, and dominate in Goodgame Empire. Commands are categorized by their primary tactical use.

### 🛠️ Getting Started & Utility
Essential commands to configure the bot, link accounts, and interact with the ecosystem.

| Command | Description |
|---|---|
| `/setup` | Set your personal language and main GGE server. They follow you on every Discord server. |
| `/link_account` | Link your Discord account to your GGE player name for quicker commands. |
| `/help` | Displays the complete user manual for the GGE Assistant bot. |
| `/status` | Checks the health of the system (Bot, NAS storage, GGE-Tracker API). |
| `/news` | Read the latest bot updates and patch notes. |
| `/discover` | Discover useful tools and community projects for GGE. |
| `/vote` \| `/support` | Vote on Top.gg (grants a 7-day ad-free shield) or join the support server. |

### 🧭 Server Configuration (admins)
The first `/server-setup` saves the server's language and GGE server; use its `language` and `server` options to change them. Storm modules are only offered on GGE servers where GGE-Tracker provides them.

| Command | Description |
|---|---|
| `/server-setup` | Interactive wizard that configures the server's language, GGE server and every alert module. Optional `language` and `server` options. |
| `/server-stop` | Stop one alert module (news, patchnotes, Hub alerts, calendar, Storm Islands, Storm forts, radar, offers) or all of them. Watch lists are kept. |
| `/calendar track` / `untrack` | Manage the alliances included in the end-of-event performance reports. |

### 📅 Events & Community
Live tracking of game events and alliance performance.

| Command | Description |
|---|---|
| `/calendar current` | Displays the complete, real-time calendar of events. |
| `/event_player` / `/event_alliance` | View a player's or an alliance's latest score, history, and participation in an event. |
| `/rift rank` / `alliance` | Rift Raid division leaderboard and an alliance's score evolution. |
| `/gt rank` / `alliance` | Grand Tournament division leaderboard and an alliance's score evolution. |

### 🏆 Rankings & Leaderboards
Live parsing of the GGE-Tracker and Empire APIs for real-time competitive analysis.

| Command | Description |
|---|---|
| `/rank event` / `gacha` | Live rankings for standard events (Nomads, Bloodcrows, etc.) and Gachas. |
| `/rank realms` / `league` | Rankings for cross-server events (Outer Realms, Horizon) and Season and League events. |
| `/rank statistics` / `contests` | Player statistics (Might, Plunder, Achievements) and specific contests (Nobility, Shapeshifters). |
| `/rank alliance` | Live rankings and statistics for alliances. |
| `/kingdom league` | Kingdoms League season ranking of your server, for players or alliances. Search a name to find a rank beyond the top 100. |
| `/woa leaderboard` | Top 100 of the latest Wheel of Affluence. |
| `/storm leaderboard` | Top 100 looters of Aquamarine. |

### 👥 Intelligence (Player & Alliance)
In-depth historical and current data for specific entities on the map.

| Command | Description |
|---|---|
| `/player profile` / `history` | A player's detailed profile and complete history. |
| `/player compare` | Comparative analysis and hazard index between players. |
| `/player dove` | The exact date and time a player's protection ended. |
| `/player chronicle` | A player's yearly Chronicle, with its recap card. |
| `/player vicinity` | What moved around a player's castles in the last 7 days. |
| `/alliance profile` / `might` | Paginated alliance profile and its Power (PP) over time. |
| `/alliance scanner` | Analyze an enemy roster in real time (Doves, PP, Targets). |
| `/alliance property` / `description` | All properties of an alliance and the history of its wall description. |
| `/server` | Global aggregated statistics of your GGE server. |
| `/woa history` / `summary` | Wheel of Affluence ticket history of a player and the consumption summary. |
| `/storm player` | A player's Aquamarine performance (latest or history). |

### ⚔️ Radars & War Tracking
The tactical core of the bot: scanning the map for targets, rivals, and free outposts.

| Command | Description |
|---|---|
| `/radar private add_player` / `add_alliance` | Personal war radar with alerts by DM (up to 16 players and 3 alliances). |
| `/radar private remove_player` / `remove_alliance` / `list` | Manage your personal radar. |
| `/radar server add_player` / `add_alliance` | Server war radar posted in a channel (up to 32 players and 5 alliances). |
| `/radar server remove_player` / `remove_alliance` / `list` | Manage the server radar. |
| `/target setup` / `search` | Configure filters and launch the search engine to find targets on the map. |
| `/fortress scan` / `stop` | Automatic radar for free fortresses (Sands, Ice, Peaks), alerts by DM. |
| `/fortress history` | A player's fortress attack history (up to 365 days). |
| `/rival start` / `add` / `list` / `stop` | Competition radar (up to 10 rivals) via Direct Messages. |

### ⛈️ Storm Islands
Tools dedicated to the Storm Islands kingdom.

| Command | Description |
|---|---|
| `/storm forts` / `isles` | Search the Storm Islands map for available forts or resource islands. |
| `/storm occupier` | List all islands currently held by a specific player. |
| `/storm status` | Freshness of the Storm Islands map scan. |

Owner-only maintenance commands use the `!` prefix (list them with `!ahelp`). They only answer the account set in `MON_ID_DISCORD`.

## 🚀 Installation & Deployment

The bot runs with Docker Compose. `docker-compose.yaml` pulls the image that GitHub Actions publishes on every push to `main` and every night.

```bash
# 1. Clone the repository
git clone https://github.com/nathael-aa/gge-assistant-bot.git && cd gge-assistant-bot

# 2. Configure environment variables (see the table below)
cp .env.example .env
nano .env

# 3. Pull the published image and start the bot
docker compose pull && docker compose up -d
docker compose logs -f
```

To run your local code instead of the published image, add an override file that builds the image:

```yaml
# docker-compose.local.yaml
services:
  discord-bot:
    build: .
    image: gge-assistant-bot:local
```

```bash
docker compose -f docker-compose.yaml -f docker-compose.local.yaml up -d --build
```

The container answers on port **60011**: point the Top.gg webhook to `http://<host>:60011/dblwebhook`. `GET /` returns 200 once the bot is connected to Discord, which is what the Docker healthcheck tests.

**Discord Developer Portal:** only the **Message Content** privileged intent is needed (for the owner `!` commands). Presence and Server Members are not used.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `DISCORD_TOKEN` | Yes | Bot token. |
| `MON_ID_DISCORD` | Yes | Discord ID of the owner: `!` commands, bypass of bans and maintenance mode. |
| `GGETRACKER_API_KEY` | No | Sent to the GGE-Tracker API as `X-Api-Key`. |
| `TOPGG_TOKEN` | No | Posts the server count to Top.gg. |
| `TOPGG_WEBHOOK_SECRET` | No | Verifies Top.gg vote webhooks. Without it, every vote is rejected. |
| `WEBHOOK_SYSTEM` | No | Discord webhook for crash reports. |
| `WEBHOOK_START` | No | Restart notifications. |
| `WEBHOOK_JOIN` / `WEBHOOK_LEAVE` | No | The bot joins or leaves a server. |
| `WEBHOOK_VOTES` | No | Top.gg votes. |
| `WEBHOOK_SYNC` | No | Reports of the game server list sync (every 3 hours). |
| `WEBHOOK_VIGILANCE` | No | Slash commands used by accounts on the watch list (`!vigi_add`). |
| `WEBHOOK_SCAN` | No | Daily server scan reports. |
| `CLICKHOUSE_HOST` or `CLICKHOUSE_URL` | No | Turns telemetry on (see below). Unset: telemetry is off. |
| `CLICKHOUSE_USER` / `CLICKHOUSE_PASSWORD` | No | ClickHouse credentials. |
| `CLICKHOUSE_INSTANCE` | No | Name of this instance in the dashboards (default: container hostname). |

Other `CLICKHOUSE_*` variables tune batching and retries; their defaults are in `observability/config.py`.

## 📊 Telemetry (optional)

When `CLICKHOUSE_HOST` is set, the bot writes its telemetry to ClickHouse. It never blocks a command: if ClickHouse is down, rows are dropped.

1. Create the database and tables once with [`database/schema.sql`](database/schema.sql). The bot never runs DDL itself.
2. Add a ClickHouse data source in Grafana with the uid `clickhouse`.
3. Import [`database/grafana/overview.json`](database/grafana/overview.json) and [`database/grafana/explorer.json`](database/grafana/explorer.json) (Dashboards → New → Import).

What is recorded:
- **Events:** every command with its outcome and duration, outbound HTTP calls, errors with their traceback, alerts sent, server scans, Top.gg votes and server-wide setups.
- **Heartbeat** (every 60 s): connection state, latency, CPU and memory, background tasks, cache and radar sizes.
- **Registry** (every hour): a full copy of user profiles, bans, vote shields and server configurations, so the community panels also count everything created before telemetry was enabled.

## 🧪 Development

```bash
python3.11 -m venv .venv   # Linux with Python 3.11: the only platform the hashed lock installs on
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install ruff pytest

ruff check .                            # lint, rules in ruff.toml
python -m pytest -q                     # unit tests
python scripts/check_locales.py --sort  # after any change to locales/en.json
```

- **Translations:** only `locales/en.json` is edited by hand; the other languages come from Crowdin (see [Community Translations](#-community-translations)).
- **CI** (`.github/workflows/full.yaml`): ruff, locale check, unit tests, `pip-audit`, Dockerfile lint, image build and Trivy scan, then the image is pushed to GHCR. It runs on every push to `main`, on pull requests (without pushing the image) and every night at 03:00.
- **Dependencies** are pinned in `requirements.txt`, a complete lock with hashes (736 hashes, generated from `requirements.in`). The Dockerfile installs with `--require-hashes`. The lock is built for Python 3.11 on Linux x86_64, the image and CI target: pip refuses it on Python 3.13 and later, because `audioop-lts` is missing from it. Dependabot proposes updates as pull requests.

## 🗺️ Architecture Diagram

```mermaid
graph TD
    %% ==== EXTERNAL SOURCES ====
    discord_api[🌐 Discord API]
    topgg_api[🌐 Top.gg API]
    gge_tracker[🌐 GGE-Tracker REST API]
    community_hub[📰 GGE Community Hub]
    gge_servers[🎮 GGE Game Servers]
    empire_api[🌉 Empire-API<br>empire-api.fly.dev]

    %% ==== NAS HOSTING ====
    subgraph nas[NAS Docker Environment]
        bot[🤖 GGE Assistant Core<br>discord.py]
        webhook[🔌 aiohttp Web Server<br>Port 5011 -> 60011]

        subgraph storage[Local JSON Storage]
            db_configs[⚙️ Configs]
            db_players[👥 Players & Votes]
            db_scans[🗺️ Server Scans]
        end
    end

    %% ==== TELEMETRY (OPTIONAL) ====
    subgraph monitoring[Telemetry - optional]
        clickhouse[(ClickHouse)]
        grafana[📊 Grafana]
    end

    %% ==== CONNECTIONS ====
    discord_api <-->|Slash Commands & Events| bot
    topgg_api -.->|POST /dblwebhook| webhook
    webhook -->|Updates Shield| db_players

    bot -->|Stats, Dumps & Offers| gge_tracker
    bot -->|Live Rankings| empire_api
    bot -->|Announcements| community_hub
    empire_api <-->|WebSockets| gge_servers
    bot <-->|Read/Write| storage
    bot -.->|Batched inserts| clickhouse
    grafana -->|SQL| clickhouse

    %% ==== STYLES ====
    classDef external fill:#e5e7eb,stroke:#4b5563,stroke-width:1.5px,color:#111827
    classDef core fill:#dbeafe,stroke:#1d4ed8,stroke-width:1.5px,color:#172554
    classDef bridge fill:#fce7f3,stroke:#be185d,stroke-width:1.5px,color:#831843
    classDef data fill:#faf5ff,stroke:#7c3aed,stroke-width:2px,color:#2e1065
    classDef telemetry fill:#fef9c3,stroke:#a16207,stroke-width:1.5px,color:#422006

    class discord_api,topgg_api,gge_tracker,community_hub,gge_servers external
    class bot,webhook core
    class empire_api bridge
    class db_configs,db_players,db_scans data
    class clickhouse,grafana telemetry
    style nas fill:#f0f7ff,stroke:#2563eb,stroke-width:2px,color:#172554
    style monitoring fill:#fffbeb,stroke:#a16207,stroke-width:1.5px,color:#422006
```

## 🌍 Community Translations

GGE Assistant speaks **English, French, German and Czech** (🇨🇿 thanks to Fany), and it is open to community translations on **[Crowdin](https://crowdin.com/project/gge-assistant)**. You can improve an existing language or bring your own: Polish, Spanish, Russian, Italian…

Crowdin is a free, browser-based translation platform connected directly to this repository:
- **No coding or GitHub knowledge required:** everything happens in a simple web editor.
- **Automatic updates:** reviewed translations come back to this repository as a pull request (branch `l10n_main`) and ship with the next build of the bot. A line that is not translated yet is shown in English.
- **Protected variables:** placeholders such as `{player}` or `{e_storm}` are highlighted, so you can focus on the text.

### How to become a translator

1. Create a free account on Crowdin (or sign in with Discord, GitHub or Google) and join the [GGE Assistant project](https://crowdin.com/project/gge-assistant).
2. Open a ticket on the [support Discord server](https://discord.gg/zrrhxp6wDj) with:
   - the language you want to translate (if it is not on Crowdin yet, it will be added for you);
   - your Crowdin username, so you can be given the **Translator** role.
3. Start translating!

> ⚠️ **One rule:** never translate or change the words inside curly braces, such as `{joueur}`, `{count}` or `{e_fort}`. Keep them exactly as they are: the bot replaces them with live data or emojis when it sends the message. The CI rejects a translation whose placeholders differ from the English text.

### For maintainers

- `locales/en.json` is the only language file edited by hand. Crowdin writes `locales/<code>.json` for every other language (`crowdin.yml`).
- Run `python scripts/check_locales.py --sort` after changing `en.json`. In the CI it checks every locale: wrong placeholders fail the build, missing lines are only reported.
- A new language also needs code changes, since Crowdin only delivers the JSON file: add its code to `SUPPORTED_LANGS` (`utils.py`), to the language choices of `/setup` and `/server-setup` (`cogs/configuration.py`) and to the welcome message buttons (`discord_bot.py`).

## 🤝 Contributing

Contributions, issues, and feature requests are welcome!
If you want to contribute to the project, please follow these steps:

1. Fork the repository
2. Create your feature branch (`git checkout -b feature/AmazingFeature`)
3. Run `ruff check .` and `python -m pytest -q`, and edit only `locales/en.json` for new texts
4. Commit your changes (`git commit -m 'Add some AmazingFeature'`)
5. Push to the branch (`git push origin feature/AmazingFeature`)
6. Open a Pull Request

## 🐛 Support & Feedback

If you encounter any bugs, have feature requests, or need help with the bot:
- Join our [Support Discord Server](https://discord.gg/zrrhxp6wDj)
- Vote for the bot on [Top.gg](https://top.gg/bot/1472309793065533493)
- Open an issue in the [Issues tab](../../issues) of this repository.
- Report security issues privately, as described in [SECURITY.md](SECURITY.md).
- Read the bot's [Terms of Service](https://gist.github.com/nathael-aa/5f62cd871397fd97807a533742b59d63) and [Privacy Policy](https://gist.github.com/nathael-aa/699f520c8b1946051964d9a88c8a0a10).

## ⚖️ License and Legal Disclaimer

The source code of GGE Assistant is licensed under the **Apache License 2.0**. See the [LICENSE](LICENSE) file for more details.

Using the bot means accepting its **[Terms of Service](https://gist.github.com/nathael-aa/5f62cd871397fd97807a533742b59d63)** and **[Privacy Policy](https://gist.github.com/nathael-aa/699f520c8b1946051964d9a88c8a0a10)**, which describe what data it collects, how long it is kept and how to have it deleted.

**Third-Party Assets & Copyright:**
- **Goodgame Empire:** This is an unofficial, community-driven project. It is **not affiliated with, endorsed, sponsored, or approved by Goodgame Studios (Altigi GmbH)**. All game assets, icons, concepts, and trademarks related to Goodgame Empire are the exclusive intellectual property of Goodgame Studios.
- **Emojis:** Custom emojis found in the `assets/` folder were sourced from the community platform [emoji.gg](https://emoji.gg). They remain the property of their respective original creators and are strictly excluded from the Apache 2.0 license.
- **Artwork:** The project's visual identity, including the main banner, profile pictures, and logo (`New_Logo_GGE-Assistant.jpg`), were generated using Artificial Intelligence.
