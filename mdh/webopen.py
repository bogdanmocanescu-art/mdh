"""Opens the web app logged in, without the access token ever being in the page or on a command line.

A one-time code (valid 2 minutes, used once) is written to <data>/web-login (mode 0600) and put in the URL's
#fragment, which browsers do not send to the server or keep in its logs. The page trades it for the token at
/api/login and keeps the token in sessionStorage. Anyone else on this machine who sees the URL (in the
process list) gets a code that has already been used or soon expires.
"""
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
TTL = 120


def new_code():
    db.ensure_data()
    code = secrets.token_urlsafe(24)
    tmp = LOGIN_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"code": code, "ts": time.time()}, f)
    os.replace(tmp, LOGIN_PATH)
    return code


def take_code(code):
    """True once for a fresh code; the code is gone afterwards either way."""
    try:
        with open(LOGIN_PATH) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return False
    ok = (isinstance(code, str) and secrets.compare_digest(code, str(d.get("code", "")))
          and time.time() - float(d.get("ts", 0)) <= TTL)
    if ok:
        try:
            os.remove(LOGIN_PATH)
        except OSError:
            pass
    return ok


def main():
    os.umask(0o077)
    base = f"http://127.0.0.1:{PORT}/"
    for _ in range(24):
        try:
            urllib.request.urlopen(base, timeout=2).close()
            break
        except OSError:
            time.sleep(0.5)
    url = base + "#login=" + new_code()
    for exe in ("google-chrome", "chromium", "chromium-browser"):
        if shutil.which(exe):
            subprocess.Popen([exe, f"--app={url}", "--class=md-harness",
                              f"--user-data-dir={os.path.expanduser('~/.config/md-harness-chrome')}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return 0
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return 0
    print(f"open this within {TTL // 60} minutes: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
