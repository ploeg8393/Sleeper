# Changelog

## [2026-12-14] - v9
- Changed `_browse_trades` in `sleeper_trade_monitor_gui-v2.py` (keeping exact internal filenames) from `filedialog.asksaveasfilename` to `filedialog.askopenfilename` so Windows no longer displays a "Do you want to replace it?" overwrite warning when selecting an existing trades JSON file to append into.
- Updated default file paths and startup auto-loader (`_auto_detect_local_files`) to automatically locate and load `sleeper_live_trades.json`, `sleeper_league_directory.json`, and `sleeper_poll_progress.json` from the script's directory (or current working directory) on launch without manual browsing.

## [2026-12-14] - v8
- Enriched the Leagues JSON structure in `sleeper_trade_monitor_gui-v2.py` (keeping exact internal filenames) so every league entry tracks `last_polled_ts` (epoch seconds, `0.0` when never polled), `last_polled_at` (ISO-8601 UTC timestamp), `poll_count`, `trades_found`, and `discovered_at`.
- Automatically sorts the Leagues JSON list **oldest-polled first** (`last_polled_ts == 0.0` never-polled leagues at index 0, followed by the stalest polled timestamps) after every batch and on launch—so newly discovered leagues and least-recently-checked leagues are always polled first across app restarts without relying on fragile pass index state.
- Updated the **League IDs (Oldest Polled First)** preview list and status bar to show live `NEVER POLLED` vs. `last: YYYY-MM-DDTHH:MM:SSZ` timestamps and remaining never-polled counts.

## [2026-12-14] - v7
- Fixed checkpoint persistence and pass-rollover handling in `sleeper_trade_monitor_gui-v2.py` so `sleeper_poll_progress.json` is written compactly without sorting 100k+ IDs on every tick, only marks leagues as checked when not aborted mid-batch, and logs an explicit rollover message (`Pass #N complete... Starting Pass #N+1`) whenever a full pass wraps back to the start.

## [2026-12-14] - v6
- Shrunk the **Trades Found** and **League IDs** preview boxes (`height=4`, fixed vertical footprint) in `sleeper_trade_monitor_gui-v2.py` to free up screen space.
- Added a dedicated **API Messages: Rate Limits (429), Backoffs & Dropped Calls** panel with live counters (`API Health`), a **Clear API Alerts** button, and detailed messages for every `HTTP 429` backoff (including `Retry-After` seconds), unexpected HTTP status, and dropped/retried network call.
- Added **automatic adaptive rate-limit throttling**: when `HTTP 429` rate-limit responses occur across consecutive batches (or spike within a batch), the poller automatically increases `Interval (sec)` and steps down `Threads` live in the GUI to keep requests comfortably under Sleeper's rate limit.

## [2026-12-14] - v5
- Updated `sleeper_trade_monitor_gui-v2.py` (keeping exact filename) so `Interval (sec)`, `Batch Size`, `Week`, and `Threads` are read dynamically on every tick—allowing live adjustments (including **Apply Suggested Interval**) while polling is actively running without stopping or restarting.

## [2026-12-14] - v4
- Fixed `PermissionError: [Errno 13] Permission denied: 'C:\Windows\System32\sleeper_poll_progress.json.tmp'` when launching `sleeper_trade_monitor_gui-v2.py` from an elevated Command Prompt or shortcut whose working directory defaults to `System32`.
- Default file paths (`sleeper_live_trades.json`, `sleeper_league_ids.json`, `sleeper_poll_progress.json`) now anchor to the script's own folder (`os.path.dirname(os.path.abspath(__file__))`) instead of `System32`, and browsing to a Leagues JSON file automatically relocates any `System32` default paths into that same folder.

## [2026-12-14] - v3
- Updated `sleeper_trade_monitor_gui-v2.py` (keeping exact filename) to log every checked league ID in `sleeper_poll_progress.json` so stopping and restarting resumes mid-pass without re-checking already-scanned leagues, and automatically starts the next pass from the beginning once all 94k+ leagues finish.
- Added an integrated **Supabase Database Push** section inside `sleeper_trade_monitor_gui-v2.py` with a configurable **Leagues to Push** cap (default `10000`), Start/Stop controls, periodic capacity checks before batch upserts, and a dedicated **Database Push Output Log** pane alongside the **Local Poller Activity Log**.

## [2026-12-14] - v2
- Added `sleeper_trade_monitor_gui-v2.py` with a rotating **Batch Cursor** (`Batch Size`, default `500` leagues/tick) and concurrent `ThreadPoolExecutor` workers (`Threads`, default `8`) so a 94,000+ league directory is scanned smoothly in ~500-league slices without stalling on a single 60-second interval.
- Added direct compatibility with `sleeper_league_directory.json` (reads both `{"leagues": [...]}` from spider v3 and `{"league_ids": [...]}` formats) and persists `cursor_index` across sessions.
- Added an optional toggle (`Expand new league IDs via rosters/managers`, off by default) so live trade polling stays fast (~500 requests/minute) without multiplying API calls by ~13x per league.

## [2026-12-14] - v1
- Updated `sleeper_to_supabase.py` to cap league pushes at `10,000` leagues (`MAX_LEAGUES_PUSH = 10000`) and run periodic row-count/capacity checks (`SPACE_CHECK_INTERVAL = 250`) to prevent out-of-space crashes.
- Added `sleeper_trade_monitor_gui.py` (Tkinter GUI, **STOPPED** at launch) with configurable poll interval, local JSON persistence for trades and league IDs without heavy DB queries, live lists for trades and league IDs, automatic trade cadence calculation with interval suggestion, Start/Stop controls, and optional one-click `Push to Git`.
