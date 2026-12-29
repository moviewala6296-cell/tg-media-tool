# 📥 Telegram Media Tool v3

Download, archive or clone messages and media from Telegram chats **you are authorised to access**.

One core, three front-ends — pick whichever you like:

| | How | Good for |
|---|---|---|
| **CLI** | `python run.py download` | scripting, servers, no GUI |
| **Web** | `python run.py serve` → http://127.0.0.1:8080 | normal day-to-day use, looks like a small app |
| **Colab** | `colab/Telegram_Media_Tool_Colab.ipynb` | big downloads on a machine that is not yours |

---

## Install

```bash
pip install -r requirements.txt      # telethon + cryptg (+ tqdm for bars)
python run.py --version
```

Python 3.10 or newer. Nothing else is needed — the web UI uses only the standard library.

## 1) Command line

```bash
python run.py login                              # asks for phone + code, saves the login
python run.py settings --set links_input="https://t.me/c/3765721254/2243"
python run.py topics                             # numbered topics table
python run.py get --plan "1:10, 2:10, 3:14, 4:9" # next 10 files of each topic
python run.py ids --ids "2250-2300, 2310"        # exact posts
python run.py batches --show                     # list batches + index.csv
python run.py batches                            # download the next batch
python run.py pack --what "downloaded batches"   # ZIP it
python run.py speedtest                          # one short check: Telegram limit or your network?
python run.py repair --action check              # history health, lost files
python run.py serve                              # the web page
python run.py update                             # pull the newest version from GitHub
```

`python run.py --help`, and `python run.py <command> --help` for every option.
Any setting can be changed for one run with `--set key=value` (or the shortcuts `--links`,
`--chunk-workers`, `--max-speed-mb`, `--no-batches` …). Settings live in `tgmedia_settings.json`
next to the program; data goes to `~/TelegramMediaTool` (`TGMEDIA_HOME` changes that).

## 2) Web page

```bash
python run.py serve                 # http://127.0.0.1:8080
python run.py serve --port 9000 --no-browser
```

The page has a **⏻ Stop server** button in the header (or Ctrl+C in the terminal). Only the
**Refresh** action reads Telegram again — everything else uses the saved channel list, so the
account is not rate-limited.

Tabs: **Actions** (one card per command, with its options), **Settings** (cards grouped by topic, a
search box, and a "Show advanced" button for the rarely used ones — saved to the same file the CLI
uses), **Login** (api_id/api_hash/phone → *Send code* → the code → *Log in*; the Log in button stays
disabled until a code was sent), **Output** (live log, progress bars, tables). Tabs are linkable:
`…/#settings`.

## 3) Colab

Open `colab/Telegram_Media_Tool_Colab.ipynb` in Colab. Step 1 installs Telethon and loads the
package (it clones your repo, or unzips `/content/tg_media_tool.zip` if you uploaded the ZIP to
`/content`), Step 2 is the settings form, Step 3 the control panel, Step 4 ZIP-and-send, Step 5
check-and-repair.

---

## What it can do

* **Chats, posts, topics, albums** — `t.me/c/…`, `t.me/name/…`, `@username`, raw chat ids.
* **Forum topics** — saved in their own folders, numbered, with a "next N" study plan.
* **Media** — photos, videos (incl. round videos), audio, voice notes, documents/PDFs, GIFs, stickers.
* **Text and captions** — to `messages.txt` and/or `messages.json` in the chat/topic folder
  (rebuilt from the database, so never duplicated).
* **Five scan modes** — `selected`, `media_only`, `messages_only`, `everything`, `info_only`.
* **Batches** — files get permanent codes `C1-B03-0147`, `index.csv` says which code is which lecture.
* **Clone** — reupload or forward to Saved Messages or another chat, with a source tag.
* **Resume** — every finished chunk is recorded; stop any time and run again.
* **History database** — nothing is downloaded twice, even after you delete the files.
* **Flood safety** — a Telegram pause is waited out in full and remembered across restarts.
* **ZIP + verify** — every byte is re-read before the ZIP gets its name; nothing is deleted until the
  copy is confirmed.
* **Check & repair** — database health, files lost before delivery, mark batches, test ZIPs.
* **Batch download from the page** — "Show batches" lists every batch with a ⬇️ Download button.
* **Quiet output** — the screen shows the important lines only; the detail goes to
  `<data_dir>/tgmedia.log` (`--debug` shows it live).
* **Uncompressed `.tar` archives** — `archive_format` is `tar` by default (no CPU spent, nothing to
  unpack twice); set it to `zip` in Settings if you prefer a ZIP.
* **Redownload everything** — the ♻️ action (or `python run.py redownload`) forgets the history for
  the scanned chats and fetches every file again; it asks for a confirmation first.
* **Colab keeps its memory on Drive** — the notebook mounts your Drive and stores the settings, the
  login and the history there, so a runtime reset costs nothing; downloads stay in `/content` and
  one run stops at 10 GB (`session_limit_gb`), the rest continues next run.
* **Self update** — the ⟳ Update button in the page header (or `python run.py update`) pulls the newest
  code from GitHub. Your settings, session, history database and downloads are never touched; restart
  the tool afterwards.
* **One folder to change** — `data_dir` is the base: `folder_template` and `history_db_path` are
  *inside it* when left empty, and moving `data_dir` (CLI `--data-dir` or the web field) carries them
  along. `python run.py db` prints the history file, the downloads folder and what the database holds.
* **Gentle on a non-Premium account** — when Telegram pauses a download, the run sets itself a
  temporary speed ceiling from what Telegram just allowed (never below 1 MB/s, +10 % after 20 s of
  calm, gone again at 60 MB/s), and the next run starts at full speed. The progress line shows
  MB/GB, and every finished run prints the folder it saved into.
* **Speed check** — a single short test (a few MB, one connection): says whether a slow download is
  Telegram's non-Premium limit, your network, or a `max_speed_mb` you set. It is a check only —
  nothing is remembered or applied to later downloads.

## What is different in v3

* **Modular package** (`tgmedia/`) instead of one 2 400-line notebook cell. Change a UI without
  touching the engine; change the engine without touching a UI.
* **The slow download is fixed.** v2 learned a "safe speed" from a FloodWait and kept it in the
  database — after one pause every later run crawled at a few MB/s (recovering 7 % per 90 s). That
  learning is gone: a cooldown is waited out, then downloads run at full speed. Defaults are also
  faster now: **1 MB chunks** (the largest Telegram allows), **6 chunk workers**, **4 files at once**.
  Set `max_speed_mb` if you *want* a ceiling.
* **Three front-ends**, one command layer (`app.run_action`).
* **AGENTS.md** — every file and every function on one line, so a change reads one file, not the tool.
* The database file, folder layout, file names, codes and settings names are **unchanged** — your
  existing history and downloads keep working.

## Layout

```
run.py                 launcher
tgmedia_settings.json  your settings (created on first run)
tgmedia/               the package (see AGENTS.md for every function)
  settings.py links.py models.py util.py       — no network, no UI
  flood.py history.py texts.py scanner.py      — Telegram reading + database
  engine.py clone.py batches.py pack.py repair.py study.py
  session.py app.py                            — login + one place per command
  ui/console.py ui/colab.py ui/web.py          — the front-ends
colab/                 the Colab notebook
tests/                 149 tests, no network needed
```

## Testing

```bash
python -m pytest tests -q
```

The engine tests use a fake Telegram client, so they run with no account and no network.

## Reusing your old login (v2 session file)

The login is the `tg_session.session` file. To keep using the login you already have:

* **CLI** — `python run.py login --api-id 12345 --api-hash yourhash --session /full/path/tg_session.session`
  (add `--db /full/path/tg_media_history.sqlite` to point at your old history). Only api_id and api_hash
  are needed — no phone, no code. `python run.py status` confirms.
* **Web page** — Login tab: type api_id, api_hash and the path to your `.session` file, then
  **Log in with this session**. The phone/code form underneath is only for a brand-new login.
* **Colab** — the old notebook kept it at `/content/tg_session.session`, and, if `save_login_to_drive`
  was ticked, also at `/content/drive/MyDrive/TelegramMediaTool/tg_session.session`. Upload it to
  `/content/` (same name), or tick `save_login_to_drive` in Step 1 and it is copied back from Drive
  automatically. Step 1 then prints "Already logged in …".
* Use the **same `api_id` and `api_hash`** as the old login — the saved key belongs to that api_id.
* One session file, one place: running the old notebook and the new tool at the same time with the
  same file can log the session out. Treat the file like a password.

## Reusing your old history database

`tg_media_history.sqlite` from v2 opens as it is — same tables, same codes, same saved channel list.

```bash
python run.py settings --set "session_name=/path/tg_session" \
                       --set "history_db_path=/path/tg_media_history.sqlite"
python run.py status                # logged in?
python run.py db                    # is this the database in use? what does it hold?
python run.py repair --action check # database health + every batch, with what is left
python run.py batches --show        # continue where the old run stopped
```

In Colab the old notebook used `/content/tg_session.session` and `/content/tg_media_history.sqlite`;
the new notebook uses the same two paths, so uploading both files to `/content/` is enough (and
`save_login_to_drive` / `use_google_drive` bring them back from Drive). A v1 database (no `media_id`
column) is upgraded automatically and the old file is kept as `….v1.bak`.

## Careful with

* `tg_session.session` is a **full login**. Never share it, never commit it.
* `remove_history_ids` (with `confirm_remove_history`) makes items download again — destructive on purpose.
* `use_google_drive` / `send_to="Google Drive"` only work inside Colab.
* Your own account's limits still apply. The tool never shortens or bypasses a Telegram cooldown.
