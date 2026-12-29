"""ZIP, copy and deliver. Nothing is deleted unless the copy that replaces it has been verified."""
from __future__ import annotations

import os
import re
import shutil
import tarfile
import zipfile
from pathlib import Path

from .batches import batch_root, catalog_rows, code_of, parse_selection
from .history import backup_history, open_history
from .util import free_name, human_size, say

CHUNK = 16 * 1_048_576


def progress_bar(total, label):
    """A tqdm bar when tqdm is installed, otherwise a plain no-op."""
    try:
        from tqdm.auto import tqdm
    except ImportError:  # tqdm is optional
        class _Bar:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def update(self, n):
                pass

        return _Bar()
    return tqdm(total=total, unit="B", unit_scale=True, desc=label)


def finished_files(folder: Path):
    """Every real file in a folder (no .part / .meta / .tmp leftovers)."""
    return sorted(p for p in Path(folder).rglob("*") if p.is_file() and not p.name.endswith((".part", ".meta", ".tmp")))


def make_zip(files, base: Path, target: Path, extra=()) -> Path:
    """Store files in a ZIP, then re-read every byte before giving it its final name."""
    target.parent.mkdir(parents=True, exist_ok=True)
    total = sum(p.stat().st_size for p in files)
    if shutil.disk_usage(target.parent).free < total + 200 * 1_048_576:
        raise ValueError(f"💽 Not enough free space to make a {human_size(total)} ZIP.")
    tmp, expected = target.with_name(target.name + ".tmp"), {}
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as z, progress_bar(total, target.name) as bar:
        for p, name in [(p, p.relative_to(base).as_posix()) for p in files] + list(extra):
            z.write(p, name)
            expected[name] = p.stat().st_size
            bar.update(p.stat().st_size)
    check_zip(tmp, expected)
    os.replace(tmp, target)
    return target


def make_tar(files, base: Path, target: Path, extra=()) -> Path:
    """Store files in an uncompressed tar (no CPU spent, nothing to decompress), then verify it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    total = sum(p.stat().st_size for p in files)
    if shutil.disk_usage(target.parent).free < total + 200 * 1_048_576:
        raise ValueError(f"💽 Not enough free space to make a {human_size(total)} tar.")
    tmp, expected = target.with_name(target.name + ".tmp"), {}
    with tarfile.open(tmp, "w") as tar, progress_bar(total, target.name) as bar:
        for p, name in [(p, p.relative_to(base).as_posix()) for p in files] + list(extra):
            tar.add(p, arcname=name)
            expected[name] = p.stat().st_size
            bar.update(p.stat().st_size)
    check_tar(tmp, expected)
    os.replace(tmp, target)
    return target


def check_tar(path: Path, expected=None):
    """Raise IOError when a tar does not hold exactly the expected files."""
    with tarfile.open(path) as tar:
        got = {m.name: m.size for m in tar.getmembers() if m.isfile()}
    if expected and got != expected:
        raise IOError("tar contents do not match the files")


def check_archive(path: Path, expected=None):
    """Check a .tar or a .zip by its name."""
    if str(path).lower().endswith(".tar"):
        return check_tar(path, expected)
    return check_zip(path, expected)


def make_archive(files, base: Path, target: Path, extra=(), fmt: str = "tar") -> Path:
    """tar (default, no compression) or zip."""
    if fmt == "zip":
        return make_zip(files, base, target.with_suffix(".zip"), extra)
    return make_tar(files, base, target.with_suffix(".tar"), extra)


def check_zip(path: Path, expected=None):
    """Raise IOError when a ZIP is damaged or does not hold exactly the expected files."""
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            raise IOError(f"ZIP is damaged at {bad}")
        if expected and {i.filename: i.file_size for i in z.infolist()} != expected:
            raise IOError("ZIP contents do not match the files")


def copy_verified(src: Path, dst_dir: Path) -> Path:
    """Chunked copy to a temporary name; an identical earlier copy is reused."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    size, dst = src.stat().st_size, dst_dir / src.name
    if dst.exists() and dst.stat().st_size == size:
        if dst.suffix not in (".zip", ".tar"):
            return dst
        try:
            check_archive(dst)
            return dst
        except (IOError, zipfile.BadZipFile, tarfile.TarError):
            say(f"🩹 {dst.name} on the destination is damaged; copying again.")
            dst.unlink()
    dst = free_name(dst)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(src, "rb") as a, open(tmp, "wb") as b, progress_bar(size, f"copy {src.name}") as bar:
        while chunk := a.read(CHUNK):
            b.write(chunk)
            bar.update(len(chunk))
    if tmp.stat().st_size != size:
        raise IOError(f"copy of {src.name} is incomplete")
    os.replace(tmp, dst)
    return dst


def set_delivered(db, paths, where):
    """Remember where a file was delivered ('yes' = safe elsewhere, or the ZIP path)."""
    with db.conn:
        for table in ("catalog", "study"):
            db.conn.executemany(
                f"""UPDATE {table} SET delivered=? WHERE COALESCE(delivered,'')!='yes' AND
                (channel_id, msg_id) IN (SELECT channel_id, msg_id FROM history WHERE file_path=?)""",
                [(where, str(p)) for p in paths],
            )


def _in_colab() -> bool:
    try:
        import google.colab  # noqa: F401

        return True
    except ImportError:
        return False


def _colab_drive():
    from google.colab import drive

    return drive


def deliver(
    cfg,
    what="downloaded batches",
    batches="",
    own_path="",
    make_a_zip=True,
    send_to="Google Drive",
    drive_folder="/content/drive/MyDrive/TelegramMediaTool/zips",
    new_drive_account=False,
    delete_originals=False,
    delete_zip_after=False,
    include_messages=False,
):
    """Zip finished batches (or any folder) and send them to Drive, the browser, or keep them."""
    root, jobs = batch_root(cfg), []  # jobs: (label, files, base, ready-made zip)
    zip_dir = cfg.zip_dir
    if what == "everything downloaded":
        what, own_path = "my own path", str(root.parent)
    if what == "downloaded batches":
        db = open_history(cfg)
        try:
            wanted = {(r["num"], r["batch"]) for r in parse_selection(db, batches, "")} if batches.strip() else None
            rows = catalog_rows(db)
        finally:
            db.close()
        for folder in sorted(root.glob("C*_B*")):
            key = tuple(int(x) for x in re.findall(r"\d+", folder.name))
            files = finished_files(folder)
            if not files or (wanted is not None and key not in wanted):
                continue
            here = {p.name.split("_")[0] for p in files}
            partial = any(
                code_of(r) not in here and r["delivered"] != "yes" for r in rows if (r["num"], r["batch"]) == key
            )
            jobs.append((folder.name + ("_partial" if partial else ""), files, folder, None))
    elif what == "ZIPs already made":      # name kept for old settings; covers .tar too
        jobs = [(z.stem, [], None, z) for z in sorted([*zip_dir.glob("*.zip"), *zip_dir.glob("*.tar")])]
    else:
        src = Path(own_path.strip())
        if not own_path.strip() or not src.exists():
            raise ValueError(f"⚙️ own_path does not exist: {own_path!r}")
        if src.is_file():
            jobs = [(src.stem, [src], src.parent, src if src.suffix == ".zip" else None)]
        else:
            jobs = [(src.name, finished_files(src), src, None)]
    if not jobs:
        print("Nothing to pack. Download something first, or choose 'ZIPs already made'.")
        return []

    to_drive = send_to == "Google Drive"
    drive = None
    if to_drive:
        if not _in_colab():
            raise ValueError("⚙️ send_to='Google Drive' works inside Google Colab only. Use 'keep here' instead.")
        if not drive_folder.startswith("/content/drive/"):
            raise ValueError("⚙️ drive_folder must start with /content/drive/")
        drive = _colab_drive()
        if new_drive_account:
            drive.flush_and_unmount()
            print("🔁 Choose the other Google account in the window that opens.")
        drive.mount("/content/drive")

    outputs = []
    for label, files, base, ready in jobs:
        print(f"\n📦 {label}")
        zipped = ready
        if make_a_zip and not ready:
            extra = []
            if include_messages:
                chats = root.parent
                extra = [
                    (p, "messages/" + p.relative_to(chats).as_posix())
                    for p in chats.rglob("messages.*")
                    if p.suffix in (".txt", ".json")
                ]
            fmt = getattr(cfg, "archive_format", "tar")
            zipped = make_archive(files, base, free_name(zip_dir / label), extra, fmt)
            print(f"✅ {zipped.suffix[1:].upper()} checked: {zipped}")
        sources = [zipped] if zipped else files

        if to_drive:
            dest = Path(drive_folder) if zipped else Path(drive_folder) / label
            copies = [
                (copy_verified(p, dest if zipped else dest / p.parent.relative_to(base)), p.stat().st_size)
                for p in sources
            ]
            print("☁️ Finishing the upload — keep this tab open…")
            drive.flush_and_unmount()
            drive.mount("/content/drive")
            wrong = [c.name for c, size in copies if not c.exists() or c.stat().st_size != size]
            if wrong:
                raise IOError(f"Upload not confirmed for {wrong}; nothing was deleted.")
            outputs += [str(c) for c, _ in copies]
            print(f"✅ On Drive: {dest}")
        elif send_to == "my PC (browser)":
            if not _in_colab():
                outputs += [str(p) for p in sources]
                print("📁 Files are ready here (browser download is a Colab feature).")
            else:
                from google.colab import files as colab_files

                for p in sources:
                    colab_files.download(str(p))
                outputs += [str(p) for p in sources]
                print("⬇️ Browser download started. Nothing is deleted; large files may be slow this way.")
        else:
            outputs += [str(p) for p in sources]

        # remember where each video now lives
        if to_drive or zipped:
            where = "yes" if to_drive else str(zipped)
            db = open_history(cfg)
            try:
                if files:
                    set_delivered(db, files, where)
                elif to_drive and zipped:  # an earlier ZIP that has now reached Drive
                    with db.conn:
                        for table in ("catalog", "study"):
                            db.conn.execute(f"UPDATE {table} SET delivered='yes' WHERE delivered=?", (str(zipped),))
                from .batches import write_index

                write_index(db, cfg)
                backup_history(db, cfg)
            finally:
                db.close()
        if delete_originals and zipped and files and not ready and send_to != "my PC (browser)":
            for p in files:
                p.unlink()
            print(f"🧹 Deleted {len(files)} original file(s).")
        if delete_zip_after and to_drive and zipped and zip_dir in zipped.parents:
            zipped.unlink()
            print("🧹 Deleted the local copy of the ZIP.")
    return outputs


__all__ = [
    "check_archive",
    "check_tar",
    "check_zip",
    "copy_verified",
    "deliver",
    "finished_files",
    "make_archive",
    "make_tar",
    "make_zip",
    "progress_bar",
    "set_delivered",
]
