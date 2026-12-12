"""Opens the web app logged in, without a secret ever appearing in a process's arguments.

1. A one-time code (valid 2 minutes, used once) is written to <data>/web-login (mode 0600).
2. A small HTML file, also 0600 in <data>/ (a folder only you can read), redirects the browser to
   http://127.0.0.1:<port>/#login=<code>. The browser is started with that file's path, which holds no secret,
   so another user who reads the process list (/proc/<pid>/cmdline) learns nothing.
3. The page trades the code at /api/login for a session token of its own, which it keeps in sessionStorage.
   The claim is atomic (the code file is renamed to a unique name before it is read), so of two simultaneous
   requests only one can succeed, and a code is gone after one attempt, right or wrong.
4. The redirect file is deleted when the code is claimed, and the server removes any left after 2 minutes.
"""
import glob
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request

from . import db

PORT = int(os.environ.get("MDH_PORT", "7788"))
LOGIN_PATH = os.path.join(db.DATA, "web-login")
PAGE_GLOB = os.path.join(db.DATA, "web-login-*.html")
TTL = 120


def _write_private(path, text):
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def new_code(port=PORT):
    """Write a fresh code and its redirect page; returns (code, page path)."""
    db.ensure_data()
    cleanup(0)          # any older code or page is void now
    code = secrets.token_urlsafe(24)
    page = os.path.join(db.DATA, f"web-login-{secrets.token_hex(8)}.html")
    url = f"http://127.0.0.1:{port}/#login={code}"
    _write_private(page, "<!doctype html><meta charset=utf-8><title>MDH</title>"
                         f"<script>location.replace({json.dumps(url)})</script>"
                         "<p>Opening MDH. If nothing happens, run <code>mdh web</code> again.</p>")
    _write_private(LOGIN_PATH, json.dumps({"code": code, "ts": time.time(), "page": page}))
    return code, page


def take_code(code):
    """True for the current code if it is fresh. Atomic: the code file is renamed away before it is read, so
    only one caller ever sees it; it is gone afterwards whatever the result."""
    claimed = f"{LOGIN_PATH}.claim-{secrets.token_hex(8)}"
    try:
        os.rename(LOGIN_PATH, claimed)
    except OSError:
        return False
    try:
        with open(claimed) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    finally:
        try:
            os.remove(claimed)
        except OSError:
            pass
    page = d.get("page")
    if isinstance(page, str) and os.path.dirname(page) == db.DATA:
        try:
            os.remove(page)
        except OSError:
            pass
    return (isinstance(code, str) and secrets.compare_digest(code, str(d.get("code", "")))
            and time.time() - float(d.get("ts", 0)) <= TTL)


def cleanup(max_age=TTL):
    """Remove redirect pages and an unclaimed code older than max_age seconds (0: all)."""
    now = time.time()
    for p in glob.glob(PAGE_GLOB) + glob.glob(LOGIN_PATH + ".claim-*"):
        try:
            if now - os.path.getmtime(p) >= max_age:
                os.remove(p)
        except OSError:
            pass
    try:
        if now - os.path.getmtime(LOGIN_PATH) >= max_age:
            os.remove(LOGIN_PATH)
    except OSError:
        pass


def main():
    os.umask(0o077)
    base = f"http://127.0.0.1:{PORT}/"
    for _ in range(24):
        try:
            urllib.request.urlopen(base, timeout=2).close()
            break
        except OSError:
            time.sleep(0.5)
    _code, page = new_code()
    target = "file://" + page          # holds no secret: the code is inside the 0600 file
    for exe in ("google-chrome", "chromium", "chromium-browser"):
        if shutil.which(exe):
            subprocess.Popen([exe, f"--app={target}", "--class=md-harness",
                              f"--user-data-dir={os.path.expanduser('~/.config/md-harness-chrome')}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return 0
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", page], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return 0
    print(f"open this file in a browser within {TTL // 60} minutes: {page}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
