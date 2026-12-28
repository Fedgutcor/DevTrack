# Changelog

All notable changes to DevTrack are documented here.

## [Unreleased]

### Fixed
- Work in files of an unknown language counts again. `detect_language` returns `None` for every extension outside `EXT_MAP` (`.mjs`, `.txt`, `.mdx`, `.cpp`, a `Makefile`…), and the totals told work from telemetry with `language != 'Telemetry'`. In SQL a null is not "different from" anything, so those rows were left out of the daily aggregate and of the day report (files, lines, top files, projects) together with the telemetry, as if nobody had written them. The filter is now null-safe (`language IS NOT 'Telemetry'`, defined once as `ES_TRABAJO`), and the aggregate's file count asks for a path, so a command (no path, no language) is still not a file. The per-language breakdown keeps listing named languages only. On one real database this had hidden 2,247 rows and about 71,000 lines since April.
- `devtrack aggregate` (`POST /aggregate`) now recomputes every day that has a stored aggregate, events or line deltas. It only walked the dates present in `loc_deltas`, so a day with events but no lines, or a day whose rows were reclassified afterwards, kept its old aggregate forever. Run `devtrack aggregate` once after upgrading: stored totals of past days change only when it runs.
- Running the test suite no longer counts as your own work. The watcher tests write real files under `.espacio-tests/` inside the repository; with the repository inside a watched root, a running DevTrack recorded them as lines written (on one day of work on DevTrack itself, 321,414 of the 524,400 lines recorded as written came from the suite). The service now ignores that folder and the test fixture enables it only for the test that asks for it. Rows recorded before this fix stay in the database; count them with `SELECT COUNT(*), SUM(lines_added) FROM loc_deltas WHERE file_path LIKE '%/.espacio-tests/%' AND language != 'Telemetry'`. Setting `language` to `'Telemetry'` on those rows in `file_events` and `loc_deltas`, then calling `POST /aggregate`, takes them out of the totals.
- The coverage canary (`scripts/canario_cobertura.py`) reported `N declared roots do not register` when they did register, only later than the single look it took after a fixed 45 s wait. It now watches the database until each probe shows up (up to `--tope`, 300 s by default), prints how long every root took, and tells `LENTO` (exit 3: registered after the deadline, the service is saving late, coverage is complete) apart from `FALLO` (exit 1: not registered). All roots are probed at once, so a healthy run takes about a second instead of 45 s per root, and every run starts with a dated header.
- File-watcher events now carry the time the change was detected. The timestamp used to be set when the event was saved, so an event waiting in the save queue was recorded minutes late, and on the following day if the wait crossed midnight.
- Recording an event no longer scans the whole history. `daily_aggregates` is recomputed on every incoming event and its four queries had no index to use: on a database with one million events, saving a single event took about 375 ms, so a burst of a few hundred file changes queued up for minutes and the daemon held half a core or more. `init_db` now creates four indexes (two covering ones on `local_date`, two on the `DATE(...)` expression the queries already use, so the results do not change) and the same event is saved in 9-21 ms. The first start after upgrading builds the indexes once: a few seconds on a large database, which grows by roughly 20 %.
- `scripts/devtrack-fleet-push.sh` no longer moves most of the database around on every push. `VACUUM INTO` rewrites the database table by table, each followed by its indexes, so when one table grows by a page everything after it shifts: on two consecutive pushes of a ~716 MiB database only 59.8 % of the pages stayed in place, and a receiver that resumes partial files in place had to fetch close to 290 MiB every 30 minutes. The snapshot now uses SQLite's online backup API from Python in a single step (`Connection.backup` with `pages=-1`), which copies the pages in the same order and keeps the unchanged ones where they were (99.9 % in a test with concurrent writes). A single step takes the read transaction once, so it does not restart like the CLI's `.backup`, which copies 100 pages at a time; the concurrent-writer test still passes, and fails if the step size is changed. The copy is switched to rollback mode so it still travels as one file. The interpreter is `DEVTRACK_PYTHON`, else the repository's `.venv`, else `python3` on the `PATH`, and it is probed first; without a working one the push falls back to `VACUUM INTO` and says so in the log. `DEVTRACK_SNAPSHOT_METHOD=vacuum` keeps the old behaviour; any other value than `pages` or `vacuum` exits 78. The snapshot is no longer compacted: free pages of the database travel with it.
- `scripts/devtrack-fleet-push.sh` could hang for hours at full CPU: sqlite3's `.backup` restarts every time another connection writes, and DevTrack writes constantly. The snapshot now uses `VACUUM INTO` (one read transaction), is capped by `DEVTRACK_SNAPSHOT_TIMEOUT` (600 s), cleans up the `-journal` sibling, and `mktemp` works on Linux too
- `scripts/devtrack-fleet-push.sh` failed on macOS with `output file already exists`: the system sqlite3 (3.43.2) rejects `VACUUM INTO` over a file that already exists, even an empty one, and `mktemp` creates it. The snapshot now goes to a path that does not exist yet, inside its own temporary directory.
- `scripts/devtrack-fleet-push.sh` no longer attempts the snapshot when it does not fit. The snapshot is a full copy of the database written to the temp directory; on a nearly full disk `VACUUM INTO` kept writing until the disk ran out and only then failed, leaving the machine with no free space for the duration of every attempt. The script now measures the free space of the temp filesystem first (`df -Pk`) and requires the database plus its WAL plus a reserve that must remain free (`DEVTRACK_SNAPSHOT_RESERVE_MB`, default 1024; 0 disables the reserve). If it does not fit, or the free space cannot be measured, nothing is copied: the log gets an `ERROR` line and the script exits 73 (`EX_CANTCREAT`), distinct from the 74 of a failed sqlite3.
- `devtrack week` showed `?` for all dates — field name was `date` but API returns `local_date`

### Added
- CSV export via `--csv` / `-c` flag on all `devtrack export` scopes (day, week, all)
- `daily_aggregates` table now populated automatically on every incoming event
- `POST /aggregate` endpoint for historical backfill of all recorded dates
- `GET /aggregate` endpoint to inspect current aggregate state
- `devtrack aggregate` CLI command to trigger backfill manually
- `devtrack report` and `devtrack range` commands documented in README

## [0.1.0] — 2025-05-08

### Initial release

- Local-first dev activity tracker (FastAPI server + CLI)
- Tracks file edits, lines added/deleted, Bash commands, sessions
- Dashboard at `localhost:17321` with Chart.js visualizations
- Contribution heatmap (GitHub-style)
- Hourly activity breakdown
- Streak tracking
- Project and language detection (auto-inferred from file paths)
- Optional AI summaries via Ollama (local, no cloud dependency)
- macOS LaunchAgent integration (`devtrack start` / `devtrack stop`)
- CLI gallery of Command Center agents
