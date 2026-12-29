# AGENTS.md — Telegram Media Tool v3

A map for any agent (or human) changing this code. **Read this file first, then only the file you need.**
Every file, every function, one line each, plus "if you want to change X, open Y".

---

## 1. The rule that shapes this codebase

The program is split by **how often a part changes**, so a change touches one file, not the whole tool:

| Layer | Files | Changes |
|---|---|---|
| Never / rarely | `util.py` `logs.py` `settings.py` `links.py` `models.py` `flood.py` `history.py` `texts.py` | almost never — data shapes, validation, the database |
| Sometimes | `scanner.py` `engine.py` `clone.py` `batches.py` `pack.py` `repair.py` `study.py` | a new Telegram feature, a download tweak |
| Often | `app.py` `session.py` | a new command, a new login step |
| Every time you want | `ui/console.py` `ui/colab.py` `ui/web.py` `cli.py` | how it looks, what the user sees |
| Tests | `tests/` | when behaviour changes |

**The core never prints for itself.** It calls the active `ProgressSink` (`progress.py`).
So a UI change never touches the engine, and an engine change never touches a UI.

```
tgmedia/
  util.py       progress.py   settings.py   links.py   models.py   runtime.py
  flood.py      history.py    texts.py
  scanner.py    engine.py     clone.py      batches.py  pack.py    repair.py   study.py
  session.py    app.py        cli.py
  ui/  console.py  colab.py  web.py
```

Data flow of one command:

```
CLI / web page / notebook
        │  (a plain dict of settings + an action name)
        ▼
settings.build_config(values) ──► Cfg            (validated, read-only)
        │
app.run_action(cfg, "download_topic", ...)        (one place per command)
        │
study.study → scanner.collect → engine.execute_downloads → history / texts
        │
progress.current.say() / .board() / .table()      (the UI that is plugged in)
```

---

## 2. Where to change what (the short list)

| You want to… | Open |
|---|---|
| add or rename a setting, change a default, change validation | `settings.py` → `defaults()`, `build_config()` |
| change how a link is understood | `links.py` → `LINK_PATTERNS`, `detect_source_pattern` |
| change a file name, a folder, a filter | `models.py` → `format_clean_filename`, `filter_reason`, `category_of` |
| change what is scanned / the saved channel list | `scanner.py` → `collect`, `channel_messages`, `scan_link` |
| change downloading (chunks, workers, retries, resume) | `engine.py` → `fast_download`, `execute_downloads` |
| change flood handling / cooldowns / the speed limit | `flood.py` → `FloodGate` |
| change the database tables or queries | `history.py` → `HistoryDB` |
| change messages.txt / messages.json | `texts.py` → `export_texts` |
| change batch codes or index.csv | `batches.py` → `assign_codes`, `code_of`, `write_index` |
| change cloning | `clone.py` → `run_clone`, `compose`, `send_media` |
| change ZIP / Drive / copy behaviour | `pack.py` → `deliver` |
| add a new command for all three UIs | `app.py` → `ACTIONS` + `run_action`, then a button in `ui/web.py` and a subcommand in `cli.py` |
| change the CLI flags | `cli.py` → `build_parser`, `OVERRIDES` |
| change the web page (HTML/CSS/JS) | `ui/web.py` → `PAGE` (one string at the bottom) and `WebApp`/`Handler` above it |
| change the speed check | `speedtest.py` → `measure` (what is downloaded) and `verdict` (the wording) |
| change how a run slows down after a Telegram pause | `flood.py` → `ease_off`, `maybe_speed_up`, `trip` (per run only!) |
| change the self update | `update.py` → `remote_version`, `download_tarball`, `copy_tree` |
| change the Colab board/tables | `ui/colab.py` → `render_board`, `render_table` |
| change what the terminal prints | `ui/console.py` → `CliSink`; base behaviour in `progress.py` → `ConsoleSink` |
| change login (phone / code / 2FA, session file, "safe to run again", closing the old client) | `session.py` → `already_logged_in`, `_drop_client`, `login_interactive`, `login_with_session`, `send_code` |
| change the Login tab (api_id/api_hash, session file, database path, phone flow) | `ui/web.py` → the `#tab-login` section of `PAGE` + the `loginSession`/`sendCode`/`doLogin` handlers in its JS |

---

## 3. Every file and every function

### `tgmedia/__init__.py` — version stamp
| Name | What it does |
|---|---|
| `__version__`, `BUILD` | version and build stamp; bump `BUILD` with every change (CLI `--version`, web footer, notebook print it) |
| `version_line()` | one-line string naming this build |

### `tgmedia/logs.py` — the debug log (file, not screen)
| Name | What it does |
|---|---|
| `log` | the one `logging` logger (`tgmedia`) every module writes to |
| `configure(path, level)` | send DEBUG to `tgmedia.log`; the terminal only when `--debug` / `TGMEDIA_LOG_LEVEL` is set |
| `debug/info/warning(message, *args)` | shortcuts used instead of `print` for anything that is not worth showing |

**Rule:** the screen is for what the user must see (`say`, tables, the board). Per-file detail,
scan pages, the ledger — `logs.debug(...)`. Never `print` the same thing twice.

### `tgmedia/util.py` — tiny helpers, no imports from the rest
| Name | What it does |
|---|---|
| `NOTICES` | deque of the last 6 notices (shown on the progress board) |
| `say(text)` | record a notice, hand it to `progress.current.say` (falls back to print) |
| `clear_notices()` | empty `NOTICES` at the start of a run |
| `human_size(n)` | `1536 → "1.50 KB"` |
| `human_time(seconds)` | `95 → "1m 35s"` |
| `safe_part(text, max_bytes=180)` | make a string safe as a file/folder name (limits BYTES) |
| `write_atomic(path, content)` | write a text file through a `.tmp` so a crash never leaves half |
| `safe_cell(value)` | spreadsheet-safe text (a leading `= + - @` gets `'`) |
| `free_name(path)` | `name_2.ext`, `name_3.ext` … when the file exists |

### `tgmedia/progress.py` — the UI plug
| Name | What it does |
|---|---|
| `FileProgress` (dataclass) | one file on the board: `name, done, total, rate_mbps, idle_sec, paused`, `.pct` |
| `BoardState` (dataclass) | everything the board shows: `head, files, speed_mbps, eta, pause_sec, pace_mbps, got, total, notices`, `.pct` |
| `ProgressSink` | base class: `say`, `board`, `table`, `line` (defaults print / do nothing) |
| `NullSink` | swallows everything (tests, library use) |
| `ConsoleSink` | terminal: notices, aligned tables, one updating status line |
| `ConsoleSink._break()` | erase the status line before printing a normal line |
| `topics(rows)`, `files(rows)`, `batches(rows)` | optional sink hooks: structured rows for a UI that draws a picker / a checklist / a download button (no-op by default) |
| `current` | the sink every module talks to |
| `set_sink(sink)` | install a UI sink, returns the old one |

### `tgmedia/settings.py` — the config module (usable on its own, no Telethon)
| Name | What it does |
|---|---|
| `KIND_FOLDERS`, `ALL_KINDS` | media kind → folder name (`photo → photos` …) |
| `CHUNK_SIZES_KB` | allowed chunk sizes: 64, 128, 256, 512, 1024 |
| `SETTINGS_FILE` | default settings file name (`tgmedia_settings.json`) |
| `data_dir()` | default data folder: `$TGMEDIA_HOME` or `~/TelegramMediaTool` |
| `drive_settings(drive_dir)` | Colab: settings/login/history on Drive, downloads in `/content`, `session_limit_gb = 10` (one run) |
| `defaults()` | **every setting with its default** — add new settings here first |
| `normalize(values)` | fill missing keys from the defaults, drop unknown keys, and give each value the type of its default (`_coerce`) |
| `_coerce(value, template)` | "512" → 512 for an int setting, "false" → False for a bool (a `<select>` sends text) |
| `load(path)`, `save(values, path)` | read/write the JSON settings file |
| `Cfg` (frozen dataclass) | the validated settings every other module reads |
| `Cfg.zip_dir`, `Cfg.clone_tmp`, `Cfg.batch_root` | folders derived from the settings (one place to change them) |
| `_id_set(name, raw)` | parse "1, 2 3" into a set of message numbers, or raise a clear error |
| `_choice(name, value, allowed)` | validate an enum setting with a clear error |
| `build_config(values, require_links=True)` | **all validation** → `Cfg` (scan_mode → text/captions/kinds, folder template, limits…). An **empty** `folder_template` / `history_db_path` means "inside `data_dir`", so moving `data_dir` moves everything |
| `tweak(cfg, **changes)` | small read-only edit (`dataclasses.replace`) |

### `tgmedia/links.py` — link parsing (pure text)
| Name | What it does |
|---|---|
| `LINK_PATTERNS` | the regex list, order matters |
| `detect_source_pattern(link)` | `(kind, info)` for one link: `priv_post`, `priv_topic_post`, `pub_post`, `username`, `raw_chat_id` … or `unknown` |
| `whole_chat(link)` | a post link → its chat link (topic/batch actions read the whole channel) |
| `parse_links(text)` | "a, b\nc" → deduped tuple |

### `tgmedia/models.py` — what a message is
| Name | What it does |
|---|---|
| `Source` (dataclass) | chat + topic: `cid, entity, title, folder_name, topic_id, topic` |
| `Item` (dataclass) | one message to save: `msg, src, kind, target, cached` |
| `media_kind(msg)` | `photo / video / audio / voice / document / animation / sticker` or `None` |
| `message_text(msg)` | the text or caption |
| `media_id(msg)` | Telegram's file id (changes if the attachment is replaced) |
| `media_size(msg)` | size in bytes |
| `category_of(msg)` | folder name for the type (`videos`, `pdfs`, `documents` …) |
| `format_clean_filename(msg, cfg)` | the tidy file name |
| `filter_reason(msg, cfg)` | `None` to keep, else why it is skipped (tick, extension, regex, size) |

### `tgmedia/runtime.py` — shared state
| Name | What it does |
|---|---|
| `client` | the one connected `TelegramClient` |
| `REFRESH` | `{"mode": "saved" \| "new" \| "full"}` — how the saved channel list is used |
| `spawn(coro)` | start a task and remember it |
| `cancel_running()` | cancel tasks left by a stopped run |
| `require_client()` | the client, or a clear "not logged in" error |

### `tgmedia/flood.py` — cooldowns, retries, optional speed limit
| Name | What it does |
|---|---|
| `StopSession` | stop the whole run (BaseException so per-file handlers cannot swallow it) |
| `FLOOD_ERRORS`, `TRANSIENT_ERRORS`, `ShortChunk` | error groups used by the retry logic |
| `FloodGate.__init__(pacing_sec, max_wait, db)` | restores a saved `cooldown_until` from the database |
| `FloodGate.remaining()` | seconds left of the current cooldown |
| `FloodGate.trip(seconds, what)` | record a Telegram pause (never shortened) |
| `FloodGate.speed_cap` | MB/s ceiling — **only** from the user's `max_speed_mb` (0 = none) |
| `FloodGate.gap` | seconds between chunk requests for that ceiling |
| `FloodGate._chunk_slot()` | reserve the next chunk slot |
| `FloodGate.wait(paced=True)` | wait out a cooldown; space API calls (`paced=True`) or not (chunks) |
| `FloodGate.note(nbytes)` | count what was downloaded, to measure the rate Telegram allows |
| `FloodGate.ease_off(wait_seconds)` | after a download pause: set **this run's** ceiling from the measured rate (bytes / (time + pause) × 0.9), never below 1 MB/s; nothing stored |
| `FloodGate.maybe_speed_up()` | 20 s calm: +10 %; above 60 MB/s the ceiling is dropped (unlimited again) |
| `FloodGate._flood_count` | 3rd pause in one run and later: wait longer (back off 20 s per extra pause, max 120 s) |
| `handle_flood(gate, exc, what)` | remember a FloodWait |
| `tg_call(gate, cfg, factory, what, timeout, retries)` | run one Telegram request: obey FloodWait, retry network errors |

> **The speed model lives here** (changed three times — read this before touching it):
> * v2 learned a "safe speed" from a FloodWait, stored it (`meta.safe_mb`) and capped every later run at
>   it → permanently slow (7 % recovery per 90 s).
> * v3.0 dropped the learning → fast, but a non-Premium account hit FloodWaits often.
> * v3.2.2 capped the *number of chunk requests in flight* → collapsed to 1 after a few pauses and the
>   download looked frozen.
> * **v3.3 (now):** the ceiling is a **rate in MB/s**, measured from what Telegram actually allowed
>   (bytes since the last pause ÷ time, pause included, × 0.9), floor 1 MB/s, +10 % after 20 s of
>   calm, dropped entirely above 60 MB/s — and **per run only, never written to the database**.
>   A 3rd pause in one run also adds a longer back-off.
>   Guarded by `tests/test_engine_download.py::test_speed_ceiling_is_per_run_only` and
>   `tests/test_speedtest.py::test_the_ceiling_comes_from_what_telegram_allowed`.

### `tgmedia/history.py` — the SQLite database (same file/tables as v2.x)
| Name | What it does |
|---|---|
| `HistoryDB.__init__(path)` | open, `journal_mode=DELETE`, `synchronous=FULL`, run `_migrate` |
| `_columns(table)`, `_migrate()` | create/upgrade every table (`history, failures, texts, clones, meta, sources, catalog, topicnums, study, scans, scan_msgs`) |
| `get_meta`, `set_meta` | small key/value store (cooldown, batch sizes) |
| `get(cid, mid)` | one history row |
| `_claimed(path, cid, mid)` | is this path already promised to another message? |
| `reserve(cid, msg, src, desired)` | pick a free path and remember it (status `pending`) so a restart resumes |
| `mark_done(cid, mid, size)` | status `done`, clear the failure |
| `backfill_media_id`, `mark_failed`, `failed_ids` | failure bookkeeping |
| `forget(cid, mids)` | delete records (history/failures/clones) — makes items download again |
| `ledger(cid)` | counts and the last 5 failures for the ledger line |
| `clone_status`, `set_clone` | clone progress per destination |
| `save_text(rec)` | insert/update one text record → `new` / `updated` / `unchanged` |
| `merge_from(other)` | merge a Drive backup without overwriting newer local records |
| `backup_to(target)` | consistent copy (keeps one older `.prev`) |
| `close()` | close the connection |
| `summary_line(db)` | one line: which database file is open, how many downloads and saved channel lists it has |
| `describe(db)` | the whole picture for `run.py db`: counts, batches, texts, and every saved channel list with its complete flag |
| `database_ok(path)` | `PRAGMA quick_check` |
| `open_history(cfg)` | open; a damaged file is set aside and restored from Drive |
| `backup_history(db, cfg)` | copy to the Drive folder when one is set |

### `tgmedia/texts.py`
| Name | What it does |
|---|---|
| `text_record(msg, src, folder, kind)` | one `texts` row: text, markdown, entities, links, date… |
| `export_texts(db, folders, cfg)` | rebuild `messages.txt` / `messages.json` from the database (never appends) |

### `tgmedia/scanner.py` — reading Telegram
| Name | What it does |
|---|---|
| `resolve_entity(kind, info, cfg, gate)` | link info → chat object (cache → dialogs search) |
| `get_forum_topics_map(entity, cfg, gate)` | `{topic_id: safe title}` for forum groups |
| `topic_of(msg)` | forum topic id of a message (`None` = General / not a forum) |
| `make_source(entity, msg, topics, topic_id)` | build a `Source` |
| `iter_history(entity, cfg, gate, start, **kw)` | newest→oldest history that survives FloodWaits and drops |
| `server_filter(cfg)` | let Telegram pre-filter only when it cannot hide anything wanted |
| `fetch_post(entity, msg_id, cfg, gate)` | the linked post + the rest of its album |
| `scan_link(link, cfg, gate)` | yield `(msg, Source)` for everything a link points at |
| `output_folder(src, cfg)` | folder for a chat/topic |
| `collect(cfg, gate, db)` | **the one scan**: saves text, filters media, returns `(items, stats, folders)` |
| — | `channel_messages` says *why* it reads the channel: no saved list for this key, a list that was never finished, or the saved list with its date and message count |
| `print_skips(stats)` | one line: what was left out and why |
| `run_info(cfg, gate)` | `info_only` report |
| `wanted(msg, src, cfg)` | topic filters for a message from the saved list |
| `_cache_add`, `_cache_state` | write the saved channel list |
| `channel_messages(link, cfg, gate, db)` | yield `(msg, src, from_saved_list)` — reads Telegram only when needed |
| `fresh_messages(todo, cfg, gate)` | re-read only the chosen messages for current file links |

### `tgmedia/engine.py` — the download engine
| Name | What it does |
|---|---|
| `STALL_SECONDS` | 90 s without data = stalled (retried, partial file kept) |
| `Speed.record(key, done, total, name)` | track progress + speed samples |
| `Speed.file_rate(st)`, `Speed.mib_per_sec()` | per-file and overall MB/s |
| `board_state(head, sp, gate, got, total, chunk_mb)` | build the `BoardState` (all UIs read this) |
| `show_board(...)` | send it to `progress.current` |
| `DcPool.sender(dc)`, `.drop(dc)`, `.close()` | borrowed connections to other data centres |
| `NeedFallback` | chunked mode cannot serve this file (CDN) → use Telethon's downloader |
| `build_file_location(msg)` | `(file location, dc_id)` |
| `cleanup_part(part)` | remove `.part` + `.meta` |
| `_telethon_download(msg, part, cfg, gate, progress)` | fallback downloader |
| `fast_download(msg, part, cfg, gate, pool, progress)` | **chunked, resumable** download (parallel chunk workers, `.meta` resume file) |
| `download_to(msg, entity, target, cfg, gate, pool, progress)` | download + verify size + rename; refreshes an expired file link |
| `trim_to_budget(items, limit_bytes)` | cut a todo list at the per-run byte budget (`session_limit_gb`; 0 = no limit) |
| `disk_allows(target, size, reserved)` | free-space check before starting a file |
| `plan_downloads(items, cfg, db, stats)` | decide what to fetch now; the ledger line per item |
| `print_ledger(db, rows)` | one summary line per chat (counts per status); the per-file lines go to the debug log |
| `Stalled` | a download stopped receiving data |
| `execute_downloads(todo, cfg, gate, db)` | run the plan in parallel, retry stalls, record results |
| `run_download(cfg, gate, db, forget_all=False)` | plain (no batches) download mode + session summary; `forget_all` forgets the history first (redownload everything) |

### `tgmedia/speedtest.py` — the one-off speed check (never a throttle)
| Name | What it does |
|---|---|
| `MAX_BYTES`, `MAX_SECONDS`, `CHUNK` | the whole budget of one check: 6 MB / 6 s / 512 KB requests |
| `pick_test_message(db)` | a downloadable file from the saved channel list (junk rows skipped) |
| `measure(msg, gate, cfg, budget_bytes, budget_seconds)` | read chunks of that one file until the budget runs out → `{bytes, seconds, mbps, chunks, flood_wait, file_size, dc}`; handles a file on another data centre |
| `types_get_file(location, offset, limit)` | builds the `GetFileRequest` (one place, so tests can fake it) |
| `latency_ms(gate, cfg)` | round-trip time of one tiny API call |
| `verdict(result, ping, limit_mb)` | plain words: Telegram's non-Premium limit, your network, or your own `max_speed_mb` |
| `refresh_message(msg, cfg, gate)` | re-read the test message — a saved list holds an expired file reference |
| `measure_with_refresh(msg, gate, cfg)` | `measure()`, refreshing the message once on FileReferenceExpiredError |
| `check_speed(cfg, gate, db, say)` | the whole check: pick a file, refresh it, ping, measure, print the verdict |

### `tgmedia/update.py` — self update from GitHub
| Name | What it does |
|---|---|
| `REPO`, `BRANCH`, `RAW_VERSION_URL`, `TARBALL_URL` | where the newest code lives |
| `KEEP_NAMES`, `KEEP_SUFFIXES` | never overwritten: settings, `.session`, `.sqlite`, `.log`, `.part` … |
| `project_root()` | the folder holding `tgmedia/` |
| `parse_version(text)` | read `__version__ = "…"` |
| `is_newer(remote, local)` | numeric compare (3.10 > 3.9) |
| `remote_version(timeout)` | the version published on GitHub — reads the raw file **and** the contents API, takes the higher one (the raw CDN lags a few minutes behind a push) |
| `_read(url, headers, timeout)` | one HTTP GET with the tool's User-Agent |
| `download_tarball(dest)`, `extract(tarball, into)` | main branch as `.tar.gz`, unpacked |
| `copy_tree(src, dst)` | copy the program files over `dst`, leaving your data alone |
| `update(root, check_only)` | check + install → `{ok, updated, from, to, files, message}` (git pull when it is a checkout, tarball otherwise) |

### `tgmedia/clone.py`
| Name | What it does |
|---|---|
| `resolve_destination(cfg, gate)` | destination entity + key (exact title match only) |
| `utf16_len(s)` | Telegram counts UTF-16 units |
| `compose(msg, src, cfg, keep_text)` | caption + shifted entities + optional source tag |
| `send_text(dest, text, entities, cfg, gate)` | send one text (splits a long tag off) |
| `send_media(dest, group, paths, cfg, gate)` | send one file or one album |
| `group_albums(items, cfg)` | keep albums together |
| `run_clone(cfg, gate, db)` | clone mode: forward or reupload |

### `tgmedia/batches.py`
| Name | What it does |
|---|---|
| `batch_root(cfg)` | folder holding one sub-folder per batch |
| `code_of(row)` | `C1-B03-0147` |
| `source_number(db, src)` | permanent number of a chat/topic |
| `assign_codes(db, items, cfg)` | give new files a permanent code + batch (never renumbers downloaded files) |
| `catalog_rows(db)` | every catalogued file with state, path, error |
| `parse_selection(db, batches, files)` | `"3, 5-7, C2-1"` / `"C1-0147"` → rows |
| `needs_download(row)` | still to fetch, or lost before delivery |
| `_exists(path)` | small path helper |
| `batch_report(db)` | one line per batch: complete / partial / not started, plus `progress.current.batches(rows)` for the page's download buttons |
| `write_index(db, cfg)` | `index.csv` (also copied to Drive) |
| `run_batches(cfg, gate, db, batches, files, force, plan_only, batches_per_run, forget_all=False)` | batch mode; honours the per-run budget unless you named a batch |

### `tgmedia/pack.py`
| Name | What it does |
|---|---|
| `progress_bar(total, label)` | tqdm if installed, else a no-op |
| `finished_files(folder)` | real files only (no `.part/.meta/.tmp`) |
| `make_tar(files, base, target, extra)` | **default archive**: an uncompressed tar, verified before the final name |
| `check_tar(path, expected)` | raise when a tar does not hold exactly the expected files |
| `check_archive(path, expected)` | pick tar or zip by the file name |
| `make_archive(files, base, target, extra, fmt)` | `tar` (default, no compression) or `zip` — from `cfg.archive_format` |
| `make_zip(files, base, target, extra)` | ZIP (stored) + re-read every byte before the final name |
| `check_zip(path, expected)` | raise if damaged or the contents differ |
| `copy_verified(src, dst_dir)` | chunked copy with verification; reuses an identical copy |
| `set_delivered(db, paths, where)` | remember where a file was delivered |
| `_in_colab()`, `_colab_drive()` | Colab detection / Drive import |
| `deliver(cfg, what, batches, own_path, make_a_zip, send_to, drive_folder, …)` | ZIP, copy to Drive/browser, delete only after verification |

### `tgmedia/repair.py`
| Name | What it does |
|---|---|
| `repair(cfg, action, batches, files, zip_folder, confirm)` | `check` · `mark as NOT downloaded` · `mark as delivered` · `test ZIP files` |

### `tgmedia/study.py` — study by topic / message id
| Name | What it does |
|---|---|
| `parse_subjects(text)` | `"English=english; Maths=math"` → rules |
| `label_of(msg, src, rules)` | topic name of a message |
| `group_topics(db, items, rules)` | `{number: (label, items)}` — numbers stay stable |
| `parse_ranges(text)` | `"2250-2300, 2310"` → list of ids |
| `parse_topic_plan(text, topics)` | `"1:10, 2:all, 3:11-20"` → plan |
| `study_row(db, it)` | state/path/delivered for one item |
| `is_pending(db, it)` | still to download? |
| `pick_by_plan(db, topics, plan)` | next N (oldest first) or exact positions |
| `show_table(title, header, rows)` | hand a table to the UI |
| `show_topics(db, topics)` | "📚 Your topics" |
| `show_files(db, rows, title, cfg)` | "📋 Files": the printed table stops at `TABLE_ROWS` (500), the `files()` hook gets **every** row for the web list |
| `TABLE_ROWS` | 500 — the cap of the printed table only; the web list pages itself (`PAGE_ROWS` = 250 per page in the page JS) |
| `study(cfg, action, topic_plan, message_ids, subjects, force)` | `refresh / topics / list / download / ids / have` |
| `tweak_source(src)` | the same `Source` without its forum topic |

### `tgmedia/session.py` — login
| Name | What it does |
|---|---|
| `_client_kwargs()` | Telethon options (retries, `flood_sleep_threshold=0`, no updates) |
| `_new_client(api_id, api_hash, session_name)` | build a client; clear error if api_id/hash are missing |
| `is_logged_in(client)` | True if a client is logged in — calls Telethon's `is_user_authorized()` (**not** `is_authorized()`, which does not exist) |
| `already_logged_in()` | True if the shared client is still logged in and answering (`get_me`) — the "safe to run again" check |
| `_drop_client()` | disconnect the old client and clear `runtime.client`, so an old login is never left open |
| `connect(api_id, api_hash, session_name)` | the shared client, connected and logged in (no prompts); drops a stale client first |
| `login_interactive(api_id, api_hash, session_name, phone)` | terminal login: nothing to do if already logged in, else drop the old client and start a new one (Telethon prompts) |
| `login_with_session(api_id, api_hash, session_name)` | **log in with an existing `.session` file — only api_id + api_hash, no phone, no code**; clear error when the file is missing or the session is not logged in |
| `send_code(api_id, api_hash, session_name, phone)` | web login step 1 (same "already logged in" check, replaces a dead client) |
| `pending_login()` | `{"phone", "sent"}` — what the web login is waiting for (shown in `/api/state`) |
| `submit_code(code, password)` | web login step 2 (handles the 2FA password) |
| `status()` | `{connected, authorized, name}` |
| `logout()` | log out and forget the client |
| `_name(me)` | display name |
| `copy_session_to_drive`, `restore_session_from_drive` | keep the `.session` file across a Colab reset |

### `tgmedia/app.py` — the commands
| Name | What it does |
|---|---|
| `ACTIONS` | every action name a UI may ask for |
| `main(cfg, batches, files, force, plan_only, batches_per_run)` | validate → connect → open history → run the mode → always close safely |
| `redownload_all` action | `main(cfg, forget_all=True)` — forgets the history for the scanned chats and fetches everything again (needs the confirm box in the page) |
| `run_action(cfg, action, **params)` | **one entry point for all UIs**: resets the channel-list mode to `saved`, runs `_run_action`, and adds `folders` (where the saved files went) to the result |
| `_run_action(...)` | the branches (one per action name) |
| `config_from(values, require_links)` | thin alias for `settings.build_config` |

### `tgmedia/cli.py`
| Name | What it does |
|---|---|
| `OVERRIDES` | `(flag, settings key, type)` shortcuts (`--links`, `--chunk-workers`, `--no-batches` …) |
| `_dest(flag)` | argparse destination name for a flag |
| `_add_overrides(parser)` | add those flags to a subcommand |
| `build_parser()` | every subcommand and its flags |
| `apply_overrides(values, args)` | flags + `--set KEY=VALUE` on top of the settings file; `_follow_data_dir` moves the paths that lived inside the old `data_dir` |
| `_typed(raw, current)` | keep the type of a setting when set from text |
| `_dispatch(args, values)` | run the chosen command (async) |
| `--debug` | also print the debug log to the terminal (it is always written to `<data_dir>/tgmedia.log`) |
| `main(argv)` | entry point: parse → load → dispatch → friendly errors |
| `LOCAL_COMMANDS` | `pack`, `repair`, `db` — they only read local files, so no login is needed |

### `tgmedia/ui/__init__.py`
| Name | What it does |
|---|---|
| `NAMES` | `("console", "colab", "web")` |
| `get(name)` | import a UI module by name |

### `tgmedia/ui/console.py`
| Name | What it does |
|---|---|
| `CliSink` | console sink that shortens long table cells |
| `_cut(text, width)` | keep the end of a long cell (file names matter at the end) |

### `tgmedia/ui/colab.py`
| Name | What it does |
|---|---|
| `bar_html(pct, colour)` | HTML progress bar |
| `render_board(state)` | the whole board as one HTML string (pure) |
| `render_table(title, header, rows)` | an HTML table (pure) |
| `ColabSink` | writes the board/tables into the notebook output |
| `colab_login(api_id, api_hash, session_name, phone)` | notebook login |
| `colab_run(values, action, **params)` | run one action from a notebook cell |

### `tgmedia/ui/web.py`
| Name | What it does |
|---|---|
| `ACTION_PARAMS` | which params each action accepts (anything else is ignored) |
| `WebSink` | turns core events into JSON events (`say`, `line`, `board`, `table`, `topics`, `files`) and keeps the last topics/files for the page |
| `WebApp._start(action, params)` | creates the task and clears `running` in a done-callback (a Stop can no longer leave the page stuck) |
| `launch_browser(url)` | opens the page with the browser's startup noise silenced (no "Broken pipe"/zygote lines). **Not** named `open_browser`: that is the `serve()` parameter, and a same-named function gets shadowed by the bool |
| `WebApp.__init__(settings_path)` | settings, event list, background asyncio loop, `WebSink` |
| `WebApp.emit(kind, **data)` | add an event |
| `WebApp.snapshot(since)` | events + running/error/result for the page |
| `WebApp.state()` | version, settings, action list, pending login, last topics/files (GET `/api/state`) |
| `WebApp.save_settings(values)` | merge the given keys into the settings and save (a partial update keeps the rest) |
| `WebApp._call(coro, timeout)` | run a coroutine on the background loop |
| `WebApp._save_login_fields(payload)` | keep api_id, api_hash, the session file path and the database path given on the Login tab |
| `WebApp.login_send(payload)` / `.login_code(payload)` / `.login_session(payload)` / `.login_status()` | login endpoints (`/api/login`, `/api/login/code`, `/api/login/session`, `/api/status`) |
| `WebApp.submit(action, params)` | start an action (refuses if one is running); `_start` keeps `self._task` and `_finished` clears it |
| `WebApp.cancel()` | stop **only** the running action task (`_cancel_tasks`); cancelling `all_tasks()` also killed Telethon's connection tasks → logout / frozen page |
| `WebApp.stop_server()` | stop the HTTP server (the ⏻ button, POST `/api/shutdown`); `serve()` sets `shutdown_cb` |
| `WebApp._work(action, params)` | the async body: runs `_run_action` with stdout captured into log events |
| `WebApp._run_action()` | connect → `build_config` → `run_action` |
| `capture_stdout(emit)` | context manager: everything printed inside becomes a `line` event on the page |
| `_EventWriter` | the stream behind `capture_stdout` (splits text into lines) |
| `Handler` | HTTP: `_send`, `_json`, `_body`, `do_GET`, `do_POST`, `_send_file` (only files this tool produced) |
| `make_server(web, host, port)` | build the server (tests use this) |
| `serve(settings_path, host, port, open_browser=True)` | start and block; `open_browser` is the bool that decides whether `launch_browser` runs |
| `PAGE` | the whole single-page UI (HTML + CSS + JS) in one string: action cards with a highlighted selection, per-action options (topic picker, file list with filters + checkboxes + select-all/range + "Download selected"), settings cards with collapsible advanced dropdowns and a search box, login tab, output log, closable result panel |

### Root files
| File | What it does |
|---|---|
| `run.py` | `python run.py …` launcher (puts this folder on `sys.path`) |
| `requirements.txt` | `telethon==1.46.0`, `cryptg==0.6.0` (speed), `tqdm` (optional bars) |
| `pyproject.toml` | packaging + the `tgmedia` console script |
| `colab/Telegram_Media_Tool_Colab.ipynb` | thin notebook: install + mount Drive + login → settings → action → pack → repair. Settings, login and history live on Drive; downloads stay in `/content`; one run is capped at 10 GB |
| `tests/` | see §5 |

---

## 4. Rules for changing this code

1. **New setting** → add to `settings.defaults()`, use it in `build_config` (validation), read it from
   `cfg` in the module that needs it, add the field to the `Cfg` dataclass, add it to a UI
   (web: `GROUPS` in `PAGE`; notebook: the settings cell; CLI: `OVERRIDES` if it is common).
2. **New command** → add to `app.ACTIONS` + `run_action`, then a button in `PAGE` (`ACTIONS` array in
   the JS) and a subcommand in `cli.py`.
3. **Never print from the core.** Use `say(...)`, `progress.current.table(...)`,
   `show_board(...)`. That is what keeps the three UIs working.
4. **Do not change the database schema** unless you also keep old files readable (`_migrate` adds
   columns; `merge_from` copies what both sides have). A user's existing `tg_media_history.sqlite`
   must keep working.
5. **Bump `BUILD` in `tgmedia/__init__.py`** with every real change — it is shown by `--version`, in
   the web footer and in the notebook.
6. Keep the emoji-light, plain-English error messages: `ValueError("⚙️ …")` for settings,
   `say("❌ …")` for a per-file problem.
7. Any change to download speed must keep the `test_no_sticky_speed_cap_after_a_flood_wait` test green.

---

## 5. Tests

```bash
python -m pytest tests -q          # 149 tests, ~10 s, no network, no account
```

| File | Covers |
|---|---|
| `tests/conftest.py` | `FakeClient` (serves `GetFileRequest` bytes, counts calls), `fake_message`, the `fake_client` fixture |
| `tests/test_engine_download.py` | chunked download, resume, rename/verify, `execute_downloads` end to end, no re-download, **no sticky speed cap**, user speed limit, chunk defaults |
| `tests/test_core_pure.py` | settings defaults + every validation error, chunk snapping, all link patterns, file names, filters, study parsing |
| `tests/test_storage.py` | history reserve/done/fail/forget/backup, texts rebuild, batch codes + selection + index.csv, study plans, pack/zip/copy/deliver, download planning limits |
| `tests/test_integration_download.py` | a whole `app.main` download run with a fake Telegram (text + media + messages.txt), second run skips, `info_only` saves nothing, and a **feature-surface check** |
| `tests/test_update.py` | version compare, the copy that leaves your settings/session/history alone, check-only, network errors |
| `tests/test_speedtest.py` | the speed check: the small budget, the file end, and every verdict (Telegram limit / network / fine / your own limit) |
| `tests/test_frontends.py` | CLI (`--version`, `--help`, `settings`, overrides, login errors), Colab HTML, the web server (page, state, save settings, action error path, download endpoint, topics/files events, the Stop race, quiet browser open) |
| `tests/test_session_login.py` | `FakeTG` client: "already logged in → do nothing", old client disconnected before a new one, `connect` reuses/replaces, `send_code`/`submit_code` |
| `tests/test_v2_compatibility.py` | a database built with the **v2 notebook's exact schema** opens, keeps its codes/batches/saved list, ignores the old `safe_mb` cap, a v1 database is upgraded with a `.v1.bak`, and `summary_line`/`describe` report what it holds |

`FakeClient` is the trick that lets the engine be tested without Telegram: it implements
`__call__(GetFileRequest) → object with .bytes`, `session.dc_id` and `is_connected()`.

---

## 6. Known limits (unchanged from v2)

* Invite links (`t.me/+…`, `joinchat`) are not supported — join the chat first.
* `info_only` scans and reports but never saves.
* Deleting originals only happens after the ZIP (and the Drive copy) is verified.
* `send_to="Google Drive"` / "my PC (browser)" are Colab-only; elsewhere they are a clear error or a no-op.
* A `FloodWait` longer than `max_flood_wait_minutes` stops the session on purpose; the deadline is
  stored in the database, so a restart still respects it.
