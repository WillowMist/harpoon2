# Harpoon2 Agent Guidelines

## Project Overview
Harpoon2 is a Django-based download manager that integrates with Sonarr/Radarr/Whisparr, multiple downloaders (RTorrent, SABnzbd, QBittorrent, AirDC++), and handles file transfers with post-processing.

## Key Conventions

### Authentication
- Dashboard, config pages (settings, managers, downloaders), queue, history, and search all require `@login_required` decorator
- Use Django's `get_user_model()` for user operations
- Custom login view at `/login/` that shows "Create Account" form if no superuser exists
- `LOGIN_URL = '/login/'` in settings to redirect to custom login

### URL Naming
- URL names use **underscores** (e.g., `archive_item`, `update_item_status`)
- URL paths use **slashes** (e.g., `/archive/<str:item_hash>/`)
- Always match URL names between `urls.py` and templates

### CSS/Theming
- Theme overrides live in `static/css/overrides/{theme}.css`
- Use overrides for theme-specific styling issues
- Modal styles may differ from page styles - test both

### Database
- Uses PostgreSQL in Docker, SQLite for local dev
- Uses Django ORM with `get_user_model()` for auth
- Boolean fields: use Python `True`/`False`, not SQLite integers

### Downloaders
- Downloader-specific logic lives in `entities/downloaders/{name}.py`
- Each downloader implements: `get_completed()`, `verify_completion()`, `get_download_info()`
- **Important**: Methods must be properly indented inside the class, not in wrapper functions

### Docker Workflow
1. Make code changes locally
2. Commit and push to GitHub
3. User will pull the updated image and restart the container
4. For celery workers after restart: `pkill -HUP -f 'celery.*worker'` to reload code (if needed)

### Testing in Container
- Access the running harpoon2 container with: `ssh docker` (no credentials required)
- Once inside: `docker exec harpoon2 python manage.py shell` for Django shell (the container's app root is `/opt/harpoon2`, and `PYTHONPATH=.` is needed for ad-hoc scripts)
- Use this for database queries, testing code changes, and debugging
- **Never edit files under `/opt/harpoon2` in the container.** Celery forks per task, so a changed file takes effect on the next task without a restart — that is production code changing under the operator's feet. Work in the local repo; the operator deploys.

### Running the Test Suite Locally
- **The test suite runs on the dev machine, not in the container.** In the container, `pytest` is not installed and the Postgres test database produces ~26 spurious errors; locally it is clean and takes ~10 s.
- A working venv exists at `/tmp/venv-h2` (Python 3.14, all of `requirements.txt` + `requirements-dev.txt`):
  ```bash
  cd /home/willow/development/harpoon2
  /tmp/venv-h2/bin/python -m pytest -q --no-header -p no:cacheprovider
  ```
  Baseline as of 2026-11-29: **131 passed, 1 skipped**.
- Two prerequisites on a fresh machine:
  1. `harpoon2/settings.py` is a tracked **symlink** to `harpoon2/settings_template.py`. If it is missing, `git checkout harpoon2/settings.py` restores it. Do not edit it.
  2. `settings_template.py`'s `LOGGING` file handler writes to `/var/log/harpoon2/django.log`. That directory must exist and be writable, or `django.setup()` raises `ValueError: Unable to configure handler 'file'`:
     ```bash
     sudo mkdir -p /var/log/harpoon2 && sudo chown -R "$(whoami)":"$(whoami)" /var/log/harpoon2
     ```
- Locally the settings fall back to SQLite (no `DB_PASSWORD` / `USE_POSTGRES` in the env) and pytest-django uses an **in-memory** SQLite test database, so no Postgres is needed.
- If `/tmp/venv-h2` is gone, recreate it: `python3 -m venv /tmp/venv-h2 && /tmp/venv-h2/bin/pip install -r requirements.txt -r requirements-dev.txt` (skip `psycopg2-binary` if it fails to build — it is not needed for SQLite tests).

### Git Workflow
- Commit often with clear messages
- Push after each logical change
- Don't commit debug code (print statements, debug files)

### No Real Item/Transfer Data in Code or Commits
- **Never include actual `Item.name` or `FileTransfer.filename` values in code comments, commit messages, PR descriptions, docstrings, log strings, exception messages, test fixtures, or committed `.planning/` artifacts.** These are user library data (torrent titles, episode names, file names) and effectively PII for the operator.
- Use generic references ("the stalled transfer", "an item with 682 file transfers") or the item's `hash` (opaque identifier) when referencing a specific record.
- Past incident: a stalled-download fix accidentally included a torrent title and an internal IP in commit messages, requiring a `--force-with-lease` rewrite. Don't repeat it.
- If a name slips into a commit, amend and force-push **before the next push** — don't layer a new commit on top of the leak.

## Documentation

### Using Context7 for Library Documentation
- **Always use Context7** when working with external libraries or frameworks (Django, Celery, PostgreSQL, etc.)
- Call `context7_resolve-library-id` first to get the library ID, then `context7_query-docs` for specific questions
- Context7 provides up-to-date documentation and code examples
- Only fall back to web search if Context7 doesn't have the library

### Common Tasks

### Adding a new downloader
1. Create `entities/downloaders/{name}.py` with class inheriting from `BaseDownloader`
2. Implement `get_completed()`, `verify_completion()`, `get_download_info()` methods
3. Add to `DOWNLOADER_TYPES` in settings
4. Add to downloader cache and check tasks
5. Export in `__init__.py`

### Fixing indentation bugs in downloaders
- Check that class methods are properly indented inside the class
- Use `grep -n "^def \|^class "` to find function/class definitions
- Methods incorrectly placed in wrapper functions will cause "not implemented" errors

### Adding protected pages
1. Add `@login_required` decorator to view function
2. Ensure `LOGIN_URL` setting points to custom login
3. Test: logout and verify redirect to `/login/`

## Transfer Pipeline Architecture (Managers)

The transfer pipeline in `itemqueue/tasks.py:transfer_files_async` is the **single shared path** for all manager/downloader combinations (except AirDC++). Understand it before changing anything around managers:

1. SFTP from seedbox → local `temp_folder` (per manager)
2. Extract ZIP/RAR archives in place
3. *(Blackhole only)* Move `temp_folder` → `final_folder`
4. Call `item.manager.post_process(item, download_path)` — **this is where each manager decides what "post-processing" means**
5. On success → `item.downloader.client.cleanup()` removes the seedbox copy
6. Mark item `Completed`

The `download_path` passed to `post_process` is the local path of the file/folder, not the seedbox path. Each manager's `post_process` translates that into whatever its API expects (Sonarr → `DownloadedEpisodesScan`, Radarr → `DownloadedMoviesScan`, Bindery → `manual-import`, etc.).

**AirDC++ is the documented exception** — it does its own thing because it pulls files off the seedbox itself rather than waiting for a download-client completion event.

### Per-manager import-target ID (`Item.clientid`)

The field is misnamed. Despite the name, it's not the *download client ID* — it's the **manager's reference ID for the record being imported**, retrieved at queue-poll time and reused in `post_process`.

- **Sonarr/Radarr/Lidarr/Whisparr/Readarr/LazyLibrarian**: store the queue row's `id` from the `/api/v3/queue` record. The arr `DownloadedEpisodesScan` / `DownloadedMoviesScan` payload uses this as `downloadClientID` to associate the import with the right queue row.
- **Bindery** (planned): store the Bindery `bookId`. The Bindery `manual-import` payload uses it as `bookId` to attach the staged file to the right catalogue book.

Two different identifiers from two different APIs, but the same role: "the handle this manager needs to find the record this file belongs to." Don't add a new field per manager — this field was made for this.

## Bindery Manager (planned)

Bindery (`https://github.com/vavallee/bindery`) is a Readarr replacement for ebooks/audiobooks. Single Go binary, SQLite, `/api/v1/*` + `/api/queue` (arr-compatible).

- Local instance: `http://192.168.1.77:8787`
- Key endpoints used by Harpoon2:
  - `GET /api/queue` — arr-compatible queue, `records[].downloadId` matches Harpoon2's `Item.hash`
  - `GET /api/v1/queue` — Bindery-native queue with `bookId`, `book{}` nested object, error messages
  - `GET /api/v1/downloadclient` — list, `name` matches Harpoon2's `Downloader.name`
- **Post-processing flow**: Harpoon2 SFTP-transfers the file to a Bindery library root (e.g., `/mnt/processing/downloads/bindery/<item>/`), then calls `POST /api/v1/queue/manual-import` with `{path, bookId, format}`. Bindery's `ImportFromPath` reads from `downloadPath`, computes a formatted destination inside its library root (`<libraryRoot>/<Author>/<Title (Year)>/<file>` or `Part 001.ext` for audiobooks), and moves/copies/hardlinks the file there. In **move** mode (the default for usenet downloads — Bindery remaps usenet auto/hardlink → move per #1542 since finished usenet jobs don't seed) Bindery also `os.RemoveAll`s the source after a successful place. In **copy** / **hardlink** mode the staged file persists — set Bindery's import mode to `move` for Harpoon2-managed items so staging files don't leak. After import Bindery records the file location against the book via `book_files`, marks the download `imported`, and emits a `bookImported` webhook.

### Bindery root resolution (where the formatted file lands)

Bindery picks the destination root using a strict priority that does NOT depend on where the staged file lives:

- **Ebook** destination root (`effectiveLibraryDir`):
  1. Author's `RootFolderID` (per-author override)
  2. `library.defaultRootFolderId` setting (global default)
  3. `BINDERY_LIBRARY_DIR` env-var (final fallback)
- **Audiobook** destination root (`effectiveAudiobookDir`):
  1. Author's `AudiobookRootFolderID` (per-author override)
  2. `BINDERY_AUDIOBOOK_DIR` env-var (no global default setting fallback)

The three roots each have a role:

| Root | Bindery's role | Used by |
|---|---|---|
| `/mnt/media/Books` | ebook destination | `BINDERY_LIBRARY_DIR` (or default setting, or author's `RootFolderID`) |
| `/mnt/media/Audiobooks` | audiobook destination | `BINDERY_AUDIOBOOK_DIR` (or author's `AudiobookRootFolderID`) |
| `/mnt/processing/downloads/bindery` | staging only | Harpoon2's `manager.folder.folder`; Bindery never places here, only reads from it |

The third root must be registered as a Bindery library root so `manual-import` accepts Harpoon2's staged path (Bindery rejects paths outside any configured root with 403). Bindery will happily move files across root boundaries in move mode (cross-device moves handled via copy-then-delete).

Paths shown above are placeholders. Operator-specific paths belong in operator configuration, not in this file.

### Bindery status mapping
- `downloading` → `Grabbed`
- `downloading` (still in progress) → `Grabbed`
- `downloaded` / `importPending` → `PostProcessing`
- `imported` → `Completed`
- `failed` / `importFailed` / `importBlocked` → `Failed`
- `importFailed` / `importBlocked` whose `errorMessage` contains the configured
  `transient_error_substring` (default: "the download may still be finishing") →
  `PostProcessing` instead of `Failed`. Lets the transfer pipeline keep
  retrying when Bindery's first attempt raced Harpoon2's SFTP.

### Bindery manager JSON options (Manager.options)

Per-manager JSON config consumed by the Bindery class. Set via the manager
form's Bindery-only panel. Defaults are empty / sensible.

| Key | Purpose |
|---|---|
| `ebook_folder` | Local staging root for ebooks. If unset, falls back to `manager.folder`. |
| `audiobook_folder` | Local staging root for audiobooks. Falls back to `ebook_folder`. |
| `ebook_category` | SABnzbd / qBittorrent category for ebooks. Set on Bindery's download client; surfaced here for reference. |
| `audiobook_category` | Same, for audiobooks. |
| `path_remap` | Comma-separated `from:to` prefixes applied at the manual-import API call. Longest-prefix-first. Used to tell Bindery to look in a path it doesn't natively see (e.g. `/mnt/processing/downloads/bindery:/downloads/books`). |
| `transient_error_substring` | Override of the default Bindery transient-error hint. Default: "the download may still be finishing". |

### Bindery queue polling
- `assign_items_to_downloaders()` currently hits `/api/v3/queue` for non-Lidarr/Readarr managers — wrong for Bindery. Bindery needs `/api/queue` (the arr-compatible one).
- Match Bindery queue rows to Harpoon2 `Item`s by `downloadId == item.hash`.
- Match Bindery's `downloadClient` (e.g., "SABnzbd") to a Harpoon2 `Downloader` by name before falling back to protocol-based assignment.

## Known Issues / Lessons Learned

- **Multiple re-runs of `transfer_files_async` create duplicate `FileTransfer` records** for the same file. The dashboard then shows double file size and 50% progress. Fixed by reusing existing `completed` records and deleting stale pending/transferring/failed ones before re-creating. See commit history.
- **Race condition on container reboot**: docker-compose's `depends_on + healthcheck` lets the app container start before Postgres/Redis are actually accepting connections. `entrypoint.sh` now has `wait_for_postgres()` / `wait_for_redis()` retry loops before running migrations.
- **RTorrent `f.multicall()` returns empty for single-file torrents** in some rTorrent versions. Use `d.is_multi_file()` + `d.base_path()` instead to detect single-file torrents and get the file path.
- **Single-file handling was scoped to AirDC++ only** for a long time — generalized to all downloaders. Per-downloader `get_download_info()` should still return `files_to_copy` for single-file items, but the destination code no longer needs to know it's AirDC++.
- **Mylar3 downloader assignment**: was failing because Mylar3's API has no `/api/v3/queue`. Fixed by extracting the downloader from the log message prefix (`[AIRDCPP]`, `[SABNZBD]`, etc.) at Item creation time.
- **`unrar` is in Debian's `non-free` repo** — python:3.12-slim only has `main`. Dockerfile adds `non-free` dynamically based on `VERSION_CODENAME`.
- **Floating version ranges in `requirements.txt` can produce an image where celery cannot start at all.** The Dockerfile does `pip install -r requirements.txt` at build time, so a rebuild silently picks up newer releases. On 2026-11-29 a rebuild pulled in `celery 5.7.0` / `kombu 5.7.0`, whose Redis transport hard-requires `redis-py >= 6.1.0`:
  ```
  kombu.exceptions.VersionMismatch: Redis transport requires redis-py versions 6.1.0 or later. You have 5.3.1
  ```
  while `requirements.txt` still pinned `redis>=5.0,<6.0`. The two ranges were mutually unsatisfiable. **The symptom is nasty and silent:** every celery process (worker, beat, watchdog) exits with status 1 *immediately*, printing only the banner and task list with **no traceback and no error message** — the exception is raised inside kombu's transport setup, below celery's logging. The web UI keeps working (gunicorn doesn't need the broker), so it looks like "just celery is down".
  - Diagnosis order that found it: `supervisorctl status` → run the worker command by hand → separate stdout/stderr → grep for ERROR/CRITICAL (nothing) → `python -c "from celery import Celery; Celery('t', broker=...).worker_main([...])"` with a **minimal** app, which reproduced the real traceback instantly.
  - Fix: `redis>=6.1.0,<7.0` and `kombu>=5.4,<6.0` (bounded), with a comment recording the coupling. redis-py 6.x is API-compatible with this codebase's usage (`Redis.from_url`, `RedisError`, `incr`/`decr`/`expire`).
  - **Lesson:** when a dependency has a hard coupling to another, pin the *pair* together and comment the coupling. A range that is individually reasonable can still be jointly unsatisfiable.
- **A per-file SFTP STAT makes a multi-thousand-file torrent unwalkable.** The remote walk used to do `listdir()` plus one `stat()` per file, so a 4,168-file torrent took ~7.3 minutes to walk — and it listed the directory *twice*, once for a fail-fast check that then discarded the names. That window was longer than the recovery cooldown (60 s) and the per-hash lease TTL (300 s), so the recovery pass deleted the FileTransfer rows the running task was still creating, every minute, and the torrent never fetched a byte.
  - `dplibs/sftp.collect_files()` now reads each directory in **one round-trip** using `listdir_attr()`, and carries the file sizes through so STEP 1 does not stat them again. Measured on the live seedbox: **437 s -> 6.7 s** for 4,168 files, with the reported sizes matching `stat()` exactly.
  - **Not every SFTP server supports the fast path**, so the method is a per-seedbox setting (`Seedbox.sftp_listing_mode`): `auto` probes the seedbox once and stores whichever method worked, `listdir_attr` pins the fast path, `listdir_stat` pins the compatible one. The probe *is* the first listing, so it costs no extra round-trip. Servers that refuse, or that return unusable attributes (`st_mode == 0`, which would make every directory look like a file), fall back automatically and the walk still completes.
  - The `files_to_copy` name filter now runs before anything that costs a round-trip. SABNzbd always supplies `files_to_copy`, so it was paying a STAT per file just to discard it.
  - **Lesson:** the cost of a remote walk is a function of the *file count*, not the payload size. A 300 MB torrent of 5 files and a 300 MB torrent of 4,000 files have completely different walk costs. Anything with a timeout or a lease has to be sized against the worst case, not the average one.

## Debugging History (2026-08-31 → 2026-09-01 incident — RESOLVED)

This section is preserved as historical context. **The 2026-09-01 production incident was resolved at some point between then and 2026-10-07** — see "Current State" below for the verified live configuration. The structural analysis of the duplicate-work race is still relevant: Phase 6 plan 1 (per-hash Redis semaphore) has not yet been implemented in code.

### Phase 5 outcome (delivered 2026-08-31 / 2026-09-01)

12 commits across 5 plans, verifier PASS (113 / 113 tests):

| Plan | Subject | Files |
|------|---------|-------|
| 05-01 | `feat(05-01)` bounded celery concurrency (`--concurrency=4 --prefetch-multiplier=1`) + `PIPELINE_HARDENING_ENABLED` feature flag (default true) + `Item.last_recovery_at` migration 0010 + supervisord edit | `c755342`, `d54bd97` |
| 05-02 | `feat(05-02)` `dplibs/retry.py` (`api_retry` + `sftp_retry` factories) wrapping 4 network call sites: `Arr.test()`, `Bindery.test()`, `poll_manager()`, 2× SFTP connect | `baa7a81`, `9040d51`, `8f2b81d`, `a4ec201` |
| 05-03 | `feat(05-03)` unified `_recover_one_item` state machine in `check_stalled_transfers` — Block A + Block B merged, 300s stall threshold pinned via freezegun, legacy path under flag=false | `2421eba`, `54bf4b2` |
| 05-04 | `feat(05-04)` `select_for_update(skip_locked=True)` row lock at top of `transfer_files_async` inside `transaction.atomic()` (PIPE-02 + COR-06) | `7ae08ea`, `c22de80` |
| 05-05 | `feat(05-05)` `retry_postprocessing` attempt cap (3) + deterministic `task_id` + `Item.last_recovery_at` 60s cooldown + `Item.attempt_count` migration 0011 | `ea12ba0`, `4bb1c41` |

### Phase 5 hot-fix patches (post-verifier, pushed 2026-09-01)

After Phase 5 was pushed, production showed the layered-architecture problem AGENTS.md §"If asked..." warned about — each surface patched, another surfaced.

3. **`fix(queue-ui)`** (`c2323f4`) — `templates/queue.html` was POSTing to URL paths that no longer existed after commit `16953cb` renamed them. All "Mark as Failed / Completed / Reset to Grabbed / Retry Transfer" clicks 404'd. Repointed to registered paths `/cancel/postprocessing/<hash>/` and `/retry/postprocessing/<hash>/`. With this, operators could finally move stuck items out of PostProcessing via the UI.

3. **`fix(postprocess)`** (`8c96cff`) — `postprocess_item` had no idempotency guard. `check_downloaders` fires every 20s and would re-dispatch `transfer_files_async` for already-PostProcessing items, since the function blindly transitioned status and queued the transfer. Added `if item.status != 'Grabbed': return` immediately after `Item.objects.get()`. Closes the duplicate-dispatch cascade at its source.

4. **`fix(views)`** (`3506ebc`) — `cancel_postprocessing` (action='retry') was flipping status to Grabbed but leaving `last_recovery_at`, `attempt_count`, and stale `FileTransfer` rows in place. After Phase 5 the recovery state machine would re-queue the item within 60s and `transfer_files_async` would no-op because transfers already existed. Added explicit state reset: NULL `last_recovery_at`, zero `attempt_count`, delete `FileTransfer` rows for this item.

### What's still broken (the layer Phase 5 did not close)

After deploying all three hot-fixes, the operator reset four items from PostProcessing → Grabbed. Within minutes:

- Celery `inspect active` showed four concurrent `transfer_files_async` tasks **all for the same item hash `44C87CC876D3326C62A1FCD438D5DB12D3C4EFC1`** (worker PIDs 29, 30, 31, 32 — all four `--concurrency=4` slots occupied by ONE item).
- gunicorn's three workers eventually timed out (they were blocked waiting for DB connections those four celery forks held), died, and the master process accepted new TCP connections with no workers to forward them to → UI timeouts on every page including direct-IP curl.
- SFTP never started for the four items — celery reserved the worker slots but the duplicate tasks were in a redundant loop (each task acquired the lock briefly, then released it; the next duplicate acquired it; repeat).

Root cause: **`select_for_update(skip_locked=True)` in `transfer_files_async` is released as soon as the `with transaction.atomic()` block exits at `itemqueue/tasks.py:418` (~10ms after acquire).** The lock is meant to close the duplicate-row race (which it does — FileTransfer rows are protected by `UniqueConstraint`), but it does NOT close the duplicate-work race. Four tasks for the same hash sequentially each spend an hour transferring the same files.

This is oracle's Hypothesis 2 from the 2026-09-01 incident report — confirmed in production after the three hot-fixes landed.

### Known items in known states (as of 2026-09-01 ~02:50 UTC — ALL CLEARED as of 2026-10-07)

- **Hash `44C87CC876D3326C62A1FCD438D5DB12D3C4EFC1`** (the long-running stalled torrent): status=Failed, 682 FileTransfer rows (~132 completed). Was the test case for the original recovery loop; now also the test case for the duplicate-work race. → **No longer in the database (2026-10-07).** Either completed, failed out, or was manually cleared.
- **Four Sonarr items** (hashes start with `SABnzbd_nzo_`, `EB7C482969E8`, `BEB1140657FC`): reset to Grabbed via the queue UI after `c2323f4` landed; were the items that triggered the 2026-09-01 incident. None have transfers. → **No longer in the database (2026-10-07).** Processed normally after Celery was restarted.
- **Celery was STOPPED** (`supervisorctl stop celery-worker celery-beat`) — the operator manually stopped it to break the duplicate-dispatch cascade. UI was responsive because gunicorn had no DB connection competition. → **Celery restarted at some point between 2026-09-01 and 2026-10-07.** Verified RUNNING 2026-10-07 (5h34m+ supervisor uptime; both `celery@…` worker and `celery@watchdog@…` nodes online, active/reserved/scheduled all empty).
- **Gunicorn was manually restarted** after its workers timed out and died (`supervisorctl restart django` from the docker host). New master pid 692, workers spawned successfully. → Surviving; new pid 36 on 2026-10-07.
- **Redis queue contained 4 stale `transfer_files_async` tasks** (task ids `ba98d627-bc0c-461b-a532-22035f34d12b`, `70c57fb7-10f9-4ee5-8cdb-559b38dcb923`, `fd5f27ce-f884-4020-8d83-81cfd3b3b0a3`, `d11e5115-2b53-4760-8f3f-757296f9120f`) — all `redelivered=True`. → **Queue is clean (2026-10-07):** `LLEN celery` = 0, `ZCARD unacked` = 0, `ZCARD unacked_index` = 0. Either consumed on restart, TTL'd out, or flushed manually.

### Current State (as of 2026-11-29) — verified live

**Services:** all four supervisor processes RUNNING (django/gunicorn, celery-worker, celery-beat, celery-watchdog). Celery has 2 nodes online (`celery@<host>` worker + `celery@watchdog@<host>` watchdog).

**Item state (n=468):** Completed=289, Failed=86, PostProcessing=81, Grabbed=12, Transferring=0.

**Two items in a 65-minute restart loop (root cause + fix below):**
- hash `BE5F7549B6FD5FCF647AB21E63BD0283441D6384` — one file of 37.8 GB
- hash `3D880CEA5BD6F0D3552BB93D7CB37459B4B4EB2D` — one file of 84.6 GB (the other 10 files of 11 are complete)

Both were observed holding the two `transfer_files_async` worker slots, with the rest of the beat pipeline starved behind them (queued `rtorrent` / `sabnzbd` / `check_downloader_failures` tasks dying with `SoftTimeLimitExceeded()` while waiting for a slot).

**Celery log volume:** `/var/log/harpoon2/` had reached **514 MB** (11 rotations of a 52 MB `celery-worker.log`). The rotation keeps it bounded but it is worth watching — the churn was the restart loop, not normal traffic.

### Large-file transfer restart loop (2026-11-29) — FIXED

**Symptom:** two large transfers restarted forever, roughly every 65 minutes, making zero net progress.

**Root causes (three, layered):**
1. `transfer_files_async` was declared `@shared_task(time_limit=3600, soft_time_limit=3300)`. A 37.8 GB file needs ~78 min at observed speed; an 84.6 GB file needs many hours. The hard limit fired as `Process 'ForkPoolWorker-N' pid=N exited with 'signal 9 (SIGKILL)'` exactly 1 h after task start.
2. paramiko 5.0.0's `SFTPClient.get()` opens the local file with `open(localpath, "wb")` — it **truncates** — and its internal `_transfer_with_callback()` always counts from 0. paramiko 5.0.0 exposes **no resume parameter anywhere in its API**. So every retry restarted the file from byte 0 and the partial was discarded.
3. `transfer_files_async` STEP 1 deleted any local file whose size != remote size ("File size mismatch … Deleting and retransferring"), throwing away valid partial progress.

**The 65-minute cycle:** task starts → SFTP pulls the giant file → `SoftTimeLimitExceeded` at 55 min → the copy loop's `except Exception` retried → `get()` truncated the ~2 GB already downloaded → restart from zero → the **hard** `task_time_limit` SIGKILLed the worker at 60 min → the FileTransfer row's `modified` froze → 5 min later `check_stalled_transfers` Phase A marked it `failed` → Phase B deleted the row and re-dispatched → the new task's size-mismatch check deleted the partial again. Repeat forever.

**The fix:**
- `dplibs/sftp.py` → `download_resumable(sftp, remote, local, callback=None, resume_from=0)`. Mirrors paramiko's own copy loop but seeks the remote handle and appends to the local file. **The ordering matters:** `reader.seek(resume_from)` must come BEFORE `reader.prefetch(remote_size)` — paramiko's `SFTPFile.prefetch()` builds its read chunks from `self._realpos`, and seeking an already-prefetched file desyncs the prefetch buffer. The callback reports **cumulative** bytes from the start of the file (including the resumed prefix) so DB progress is meaningful across attempts. Verified byte-for-byte against the live seedbox (sha256 of the resumed tail matched the remote exactly).
- `classify_local_file(local_path, remote_size)` → `complete` / `partial` / `oversized` / `missing`, driving STEP 1: complete → skip the download; partial → **keep** the file and resume it; oversized → delete and re-download; missing → fresh.
- STEP 2 computes the resume offset from the actual on-disk size at each attempt, so a partial left by a killed worker is continued rather than restarted.
- `SoftTimeLimitExceeded` / `TimeLimitExceeded` are re-raised **before** the generic `except Exception`, so they do not count as copy failures and do not burn one of the 3 retries. The partial and the `transferring` row are left in place for the recovery loop to resume.
- `dispatch_transfer(item_hash, countdown=None)` replaces every `transfer_files_async.delay(...)` / `.apply_async(...)` call site, applying size-derived task time limits.
- `stall_threshold_for(file_size)` gives files ≥ 5 GiB a 15-minute stall window instead of 5, so a slow-but-alive multi-GB pull is not declared stalled.

**New settings** (`harpoon2/settings_template.py`, all env-overridable):

| Key | Default | Purpose |
|---|---|---|
| `TRANSFER_TASK_SOFT_TIME_LIMIT` | `7200` (2 h) | Base soft limit for the transfer task |
| `TRANSFER_TASK_TIME_LIMIT` | `7800` (2 h 10 m) | Base hard limit |
| `TRANSFER_ASSUMED_BYTES_PER_SECOND` | `4194304` (4 MiB/s) | Floor throughput used to scale the soft limit for big items |
| `TRANSFER_MAX_TASK_TIME_LIMIT` | `21600` (6 h) | Ceiling for the derived limit |
| `STALL_LARGE_FILE_BYTES` | `5368709120` (5 GiB) | Size at which the longer stall window applies |
| `STALL_THRESHOLD_LARGE_FILE_SECONDS` | `900` (15 min) | The longer stall window |

**Why the limits are deliberately moderate:** a transfer task holds one of the pool's worker slots for its whole run, and a long-held slot starves the beat pipeline (poll / assign / check tasks, each every 20 s). Resume makes being cut *cheap* — the partial survives — so the limit only needs to comfortably cover a normal transfer, not the slowest possible one. Everything in this operator's library except two files is ≤ 141 MB and finishes in seconds.

**Worker pool widened:** `MAX_CONCURRENT_TRANSFERS` 2 → 6 and `supervisord.conf` `--concurrency` 4 → 8. The pool must be wider than the transfer cap or the extra transfers just sit in the queue — and a queued task's soft time-limit timer is already running, so they die with `SoftTimeLimitExceeded()` before they ever start. The 2 spare slots are what keep the beat pipeline alive while transfers run. Postgres math: 8 forks + 6 gunicorn + ~2 transient = 16 of 100 connections.

**Phase 6 status:**
- Plan 1 (per-hash Redis `INCR` semaphore) — **DONE.** Commit `8e4514d` (`feat(06-01): per-hash Redis semaphore in transfer_files_async`). `_get_redis_client()` + `transfer_lock:{item_hash}` INCR/DECR with a 300s TTL; fails open when Redis is down.
- Plan 2 (drain-on-idle dispatch gates) — **DONE.** Commits `59c11b0` (`feat(06-02): drain-on-idle dispatch gates in check_downloaders and _recover_one_item`) and `f756651` (`test(06-02): pin drain-on-idle dispatch behavior`). `_active_transfer_count()` in `itemqueue/tasks.py` caches the celery inspect result for 5s and gates dispatch when count >= `MAX_CONCURRENT_TRANSFERS`.
- Plans 3–5 — not started.

**Correction (2026-10-07 entry was wrong):** an earlier revision of this file claimed plan 1 was "NOT in code". It is in code and has been since `8e4514d`. Both plan 1 and plan 2 shipped before the live state was verified on 2026-10-07.

### Operational notes (current)

- Container name is `harpoon2` (NOT `harpoon2-app` — older AGENTS.md references were stale).
- Postgres container is `harpoon2-postgres`. Redis container is `harpoon2-redis`.
- Access from this dev machine: `ssh docker` (no credentials required), then `docker exec harpoon2 ...`.
- `supervisord.conf` runs gunicorn with `--workers 3 --threads 2 --timeout 60` (from earlier commit `21cf0c1`).
- Celery worker command is `celery -A harpoon2 worker -l debug --concurrency=8 --prefetch-multiplier=1 --max-tasks-per-child=10`.
- Postgres `max_connections = 100`, `CONN_MAX_AGE = 60s` (in `harpoon2/settings_template.py`).
- `redis-cli` is in the `harpoon2-redis` container (NOT the `harpoon2` app container) — use `docker exec harpoon2-redis redis-cli …` for queue inspection/flush.
- **The "do not restart celery" warning from 2026-09-01 is no longer in effect.** Celery is already running, the queue is clean, and the 4 stale task ids are gone. Both Phase 6 plan 1 (per-hash semaphore) and plan 2 (drain-on-idle) are in code.

### If asked "why is the recovery looping" / "what's the duplicate-work race", answer:

> Two different loops have bitten this project — establish which one before patching. The **2026-09-01** one was duplicate *work*: multiple dispatch paths could each queue `transfer_files_async` for the same item hash within the same second, and the `select_for_update(skip_locked=True)` row lock in `transfer_files_async` (Phase 5-04) only protected against duplicate *rows* (FileTransfer uniqueness), not duplicate *work* — the lock is released as soon as the `with transaction.atomic()` block exits. Phase 5 closed three layers, the three hot-fix patches closed two more, and Phase 6 plan 1 (per-hash Redis semaphore) + plan 2 (drain-on-idle) closed the rest. The **2026-11-29** one was a *large-file* loop: the task's 1 h time limit killed multi-GB transfers, paramiko 5.0.0 cannot resume (its `get()` truncates and there is no resume parameter in the API), and the size-mismatch check deleted the partial — so the transfer restarted from zero every 65 minutes. That is fixed by `dplibs/sftp.download_resumable` plus the skip/resume/redownload classification. **Do not chase symptoms with another hot-patch.**
