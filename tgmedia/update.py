"""Self update: pull the newest code from GitHub into this folder.

    python run.py update            # update now
    python run.py update --check    # only say whether a newer version exists

The web page has the same thing behind the ⟳ Update button. Your settings, session file,
history database and downloads are never touched — only the program's own files.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from . import __version__

REPO = "moviewala6296-cell/tg-media-tool"
BRANCH = "main"
RAW_VERSION_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/tgmedia/__init__.py"
API_VERSION_URL = f"https://api.github.com/repos/{REPO}/contents/tgmedia/__init__.py?ref={BRANCH}"
TARBALL_URL = f"https://codeload.github.com/{REPO}/tar.gz/refs/heads/{BRANCH}"
UA = {"User-Agent": "tg-media-tool"}

#: files an update never overwrites (your data, not the program)
KEEP_NAMES = {"tgmedia_settings.json", ".git"}
KEEP_SUFFIXES = (".session", ".sqlite", ".log", ".part", ".meta", ".bak", ".prev")


def project_root() -> Path:
    """The folder that holds `tgmedia/` and `run.py`."""
    return Path(__file__).resolve().parent.parent


def parse_version(text: str) -> str:
    """Read `__version__ = "3.3.0"` out of the package file."""
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text or "")
    return match.group(1) if match else ""


def _parts(version: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", version or "")[:3]) or (0,)


def is_newer(remote: str, local: str) -> bool:
    """True when the GitHub version is higher than the one running."""
    return _parts(remote) > _parts(local)


def _read(url: str, headers: dict | None = None, timeout: float = 15.0) -> str:
    request = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def remote_version(timeout: float = 15.0) -> str:
    """The version number published on GitHub ('' when it cannot be read).

    Two sources: the raw file (fast, but a CDN cache can lag a few minutes behind a push)
    and the contents API. The higher one wins.
    """
    found = []
    for url, headers in (
        (RAW_VERSION_URL, {}),
        (API_VERSION_URL, {"Accept": "application/vnd.github.raw"}),
    ):
        try:
            found.append(parse_version(_read(url, headers, timeout)))
        except Exception:  # one source is enough
            continue
    found = [v for v in found if v]
    return max(found, key=_parts) if found else ""


def download_tarball(dest: Path, timeout: float = 60.0) -> Path:
    """Download the main branch as a .tar.gz into `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / "update.tar.gz"
    with urllib.request.urlopen(TARBALL_URL, timeout=timeout) as response, open(target, "wb") as fh:
        shutil.copyfileobj(response, fh)
    return target


def extract(tarball: Path, into: Path) -> Path:
    """Unpack and return the single top folder inside."""
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball, "r:gz") as tar:
        try:
            tar.extractall(into, filter="data")
        except TypeError:  # Python < 3.12 has no filter argument
            tar.extractall(into)
    folders = [p for p in into.iterdir() if p.is_dir()]
    if len(folders) != 1:
        raise ValueError("the downloaded archive does not look like this project")
    return folders[0]


def _skip(path: Path) -> bool:
    return path.name in KEEP_NAMES or path.suffix in KEEP_SUFFIXES


def copy_tree(src: Path, dst: Path) -> list:
    """Copy the program files over `dst`; your data files are left alone."""
    written = []
    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        if any(part in ("__pycache__", ".pytest_cache", ".git") for part in rel.parts) or _skip(item):
            continue
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
        written.append(str(rel))
    return written


def update(root: Path | None = None, check_only: bool = False, timeout: float = 15.0) -> dict:
    """Check GitHub and install the newest code. Returns a small report dict."""
    root = Path(root or project_root())
    local = __version__
    try:
        remote = remote_version(timeout)
    except Exception as exc:  # no network, no GitHub — say so plainly
        return {"ok": False, "local": local,
                "error": f"Could not reach GitHub: {type(exc).__name__}: {exc}"}
    if not remote:
        return {"ok": False, "local": local, "error": "Could not read the version on GitHub."}
    if not is_newer(remote, local):
        return {"ok": True, "updated": False, "local": local, "remote": remote,
                "message": f"Already up to date — {local}."}
    if check_only:
        return {"ok": True, "updated": False, "behind": True, "local": local, "remote": remote,
                "message": f"Update available: {local} → {remote}."}

    if (root / ".git").exists():  # a git checkout: the cleanest way
        proc = subprocess.run(["git", "-C", str(root), "pull", "--ff-only"], capture_output=True, text=True)
        if proc.returncode == 0:
            return {"ok": True, "updated": True, "from": local, "to": remote, "files": 0,
                    "message": f"Updated {local} → {remote} (git pull). Restart the tool."}

    with tempfile.TemporaryDirectory() as tmp:
        tarball = download_tarball(Path(tmp), timeout=max(timeout, 60.0))
        source = extract(tarball, Path(tmp) / "unpacked")
        written = copy_tree(source, root)
    return {"ok": True, "updated": True, "from": local, "to": remote, "files": len(written),
            "message": f"Updated {local} → {remote} ({len(written)} files). Restart the tool."}
