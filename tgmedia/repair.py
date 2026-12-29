"""Check and repair: database health, lost files, marking batches, testing ZIPs."""
from __future__ import annotations

from pathlib import Path
import zipfile

from .batches import batch_report, catalog_rows, code_of, needs_download, parse_selection, write_index
from .history import backup_history, open_history
from .pack import check_archive


def repair(cfg, action="check", batches="", files="", zip_folder="", confirm=False):
    """Step 6. Changes need the confirm box."""
    if action == "test ZIP files":
        found = sorted([*Path(zip_folder).rglob("*.zip"), *Path(zip_folder).rglob("*.tar")])
        for z in found:
            try:
                check_archive(z)
                print(f"✅ {z.name}")
            except (IOError, zipfile.BadZipFile) as exc:
                print(f"❌ {z.name}: {exc} — delete it and pack that batch again.")
        print(f"{len(found)} ZIP file(s) checked.")
        return
    db = open_history(cfg)  # damaged history is repaired here automatically
    try:
        if action == "check":
            print("🩺 History database:", db.conn.execute("PRAGMA integrity_check").fetchone()[0])
            rows = catalog_rows(db)
            lost = [code_of(r) for r in rows if r["state"] == "done" and needs_download(r)]
            failed = [code_of(r) for r in rows if r["error"]]
            if lost:
                print(f"⚠️ Lost before delivery (the next run fetches them): {', '.join(lost[:40])}")
            if failed:
                print(f"❌ Failed: {', '.join(failed[:40])}")
            batch_report(db)
            print(f"📄 Index: {write_index(db, cfg)}")
        else:
            if not (batches.strip() or files.strip()):
                raise ValueError("⚙️ Type the batches or file codes to change.")
            chosen = parse_selection(db, batches, files)
            if not confirm:
                print(f"⚠️ This would change {len(chosen)} file(s): {action}. Tick confirm and run again.")
                return
            for r in chosen:
                key = (r["channel_id"], r["msg_id"])
                if action == "mark as NOT downloaded":
                    db.forget(key[0], [key[1]])
                    state = None
                else:  # "mark as delivered"
                    if r["state"] != "done":
                        continue
                    state = "yes"
                with db.conn:
                    db.conn.execute(
                        "UPDATE catalog SET delivered=? WHERE channel_id=? AND msg_id=?", (state, *key)
                    )
            write_index(db, cfg)
            print(f"✅ Updated {len(chosen)} file(s).")
        backup_history(db, cfg)
    finally:
        db.close()
