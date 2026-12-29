# qPanel

qPanel is a web-based management tool for qBittorrent, designed to automate torrent management tasks such as:

- applying seeding rules (i.e. `if a torrent has tag noHL, set seeding time to 43200 minutes`);
- finding torrents without hard links;
- pausing cross-seeded torrents;
- finding unregistered torrents;
- finding better releases for your Sonarr/Radarr libraries, Upgradinatorr-style.

![demo](qpanel_demo.gif "qPanel demo")

The tool can:
- apply rules to torrents that match the specified criteria, for example:
    - If a torrent has tag `noHL`, set `Share Limit Time` to `43200 minutes`;
    - If a torrent has tag `noHL`, seed it for as long as its tracker requires (per-tracker seed times are set under **Settings → Tracker seed times**), then let qBittorrent stop it;
    - If one of the `trackers` is `bt.t-ru.org`, set `Max Upload Speed (KiB/s)` to `10`.
- tag torrents that don't have hard links with tag `noHL` (useful for torrent clients used by Sonarr/Radarr; hard links between torrents, such as cross-seed link copies, don't count), optionally skipping completed downloads that are still waiting for import in Sonarr/Radarr (e.g. "Manual Import required");
- pause cross-seeded torrents;
- tag "unregistered" torrents with tag `unregistered`;
- remove the qBittorrent category from completed downloads that Sonarr/Radarr won't import because they are "Not a Custom Format upgrade" or, as a separate option, a lower quality ("Not an upgrade") for existing files, so they leave the arr queue but keep seeding (configure Sonarr/Radarr instances under **Instances**);
- find upgrades that Sonarr/Radarr miss: they only grab upgrades that appear in their RSS feeds, so a better release uploaded before a movie was added (or before its profile or custom formats changed) is never found. Like [Upgradinatorr](https://github.com/angrycuban13/Just-A-Bunch-Of-Starr-Scripts/tree/main/Upgradinatorr), qPanel searches a few random movies/series every few hours and tags them, so each is checked once per round. Nothing is downloaded: the best release the arr would accept is listed on the **Upgrades** page, where you grab it by hand.

## Getting Started

### Prerequisites

- Docker
- Docker Compose

### Installation

1.  **Clone the repository:**
    ```bash
    git clone https://github.com/liamniou/qpanel.git
    cd qpanel
    ```

2.  **Create a `.env` file** to specify the port you want to run the application on:
    ```
    FLASK_PORT=5000
    ```

3.  **Run the application:**
    ```bash
    docker compose up -d
    ```

4.  **Access the application** by navigating to `http://localhost:5000` in your web browser.

## Configuration

All configuration is done through the web interface:

- **Instances** – your qBittorrent clients and the Sonarr/Radarr instances qPanel talks to. Each qBittorrent instance has its own page with sections for *Connection*, *Download paths*, *Hard links (noHL)*, *Torrent hygiene* (cross-seed pausing, unregistered tagging), *Orphaned files* and *Seeding rules* (assign rules to the instance and set their order). Each Sonarr/Radarr instance has its own page too, with *Connection*, *Queue cleanup* (clearing the category of "Not a Custom Format upgrade" and lower-quality downloads) and *Upgrade checks*. Both kinds of instances are listed in the sidebar with their status.
- **Seeding rules** – reusable seeding/speed limits, matched by tracker, tag or category (exact category name). Each instance runs its assigned rules top to bottom in its own order (reorder them with the arrows in the instance's *Seeding rules* section): every matching rule applies, a later rule overrides limits set by an earlier one, and a rule with **Stop processing other rules** ends the chain for torrents it matches (leave its limits empty for a pure "stop" rule, which also excludes matching torrents from automatic `noHL` tagging). With **Use tracker seed time**, a rule sets the seeding time limit to the seed time of the torrent's tracker from *Settings → Tracker seed times* (the longest if several of its trackers have one); its `Share Limit Time` then only applies to torrents whose trackers have no seed time. When the limit is reached, qBittorrent applies its share limit action (e.g. stops the torrent).
- **Upgrades** – better releases found for your Sonarr/Radarr libraries, which can be filtered by instance (each Sonarr/Radarr instance's page links to its own). The checks are set up under *Upgrade checks* on each Sonarr/Radarr instance's page (off by default). Each check runs an interactive search for a few random monitored movies (Radarr) or series (Sonarr, one search per monitored season) that don't have the instance's tag yet (default `upgradinatorr`), optionally only those with a given status or quality profile and without a tag you choose to skip. The best release the arr would grab is listed under *Found*, with the current file's quality, custom format score and size next to it. The score's color goes from yellow to green with the gain: under 100 is negligible (repack, release group), 100+ minor (audio format), 1,000+ moderate (HDR, better encode), 10,000+ significant (source, resolution) and 100,000+ major, which fits the scores of [Dictionarry](https://dictionarry.dev)'s profiles; a release of the same size as the current file is most likely the same one, so it's always yellow. The size is green if the release is smaller than what it replaces; checked items get the tag, and once all have it the tag is removed from all of them and a new round starts (or checks stop, if you turn that off). Sonarr keeps every release an interactive search returns in memory for 30 minutes, and a season of a long-running show can return over a thousand, so a Sonarr check stops before its searches would return more than 2,500 releases (it expects each season to return as many as the one before) and finishes that series in the next check. **Grab** sends a release to the download client through the arr (if the arr has forgotten the search, qPanel searches again and grabs the same release), **Dismiss** hides it until a different release is found, and **Re-check** searches again. Found releases are dropped when the movie or season changes in the arr, e.g. after an RSS upgrade.
- **Orphaned files** – files on disk that no torrent uses, found by each qBittorrent instance's orphaned files scan, which can be filtered by instance (each qBittorrent instance's page links to its own).
- **Settings** – jobs (how often each one runs, its latest result, and buttons to run one or all of them now), cache, notifications (Telegram/Discord), tracker seed times (one per tracker found on your qBittorrent instances, in days), the log of changes qPanel made to your torrents (which can be filtered by instance) and maintenance actions.

## Metrics

qPanel serves Prometheus metrics on `/metrics` (e.g. `http://localhost:5000/metrics`). Per-instance metrics have a `qbit_instance` (qBittorrent) or `arr_instance` (Sonarr/Radarr) label with the instance's name in qPanel.

| Metric | Description |
|---|---|
| `qpanel_orphaned_files`, `qpanel_orphaned_files_size_bytes` | Orphaned files found by the last scan and their total size (instances with the scan enabled) |
| `qpanel_instance_up` | `1` if qPanel reached the qBittorrent instance on its last check |
| `qpanel_torrents` | Torrents on the instance |
| `qpanel_tagged_torrents`, `qpanel_tagged_torrents_size_bytes` | Torrents tagged `noHL` or `unregistered` (`tag` label) and their total size |
| `qpanel_rule_matched_torrents` | Torrents each assigned rule (`rule` label) matched in the last scheduler cycle |
| `qpanel_actions_total` | Changes qPanel made, by `action`: `rule_applied`, `nohl_tagged`, `nohl_untagged`, `unregistered_tagged`, `unregistered_untagged`, `cross_seed_paused`, `category_removed` |
| `qpanel_upgrades_available` | Better releases found by the upgrade checks and waiting under *Upgrades → Found*, as shown on each Sonarr/Radarr card of the dashboard (instances with upgrade checks on or found releases) |
| `qpanel_scheduler_last_run_timestamp_seconds`, `qpanel_scheduler_last_run_duration_seconds`, `qpanel_scheduler_phase_duration_seconds` | When the last scheduler cycle finished, how long it took, and how long each phase (`phase` label) took in the last cycle that ran it. A cycle runs the jobs that are due |

Torrent and tag counts are taken at the start of each scheduler cycle.

