"""Subscription availability and forecast for the Claude and ChatGPT (Codex) logins.

Sources, all read-only:
- Claude: the usage endpoint Claude Code's own /usage screen reads, called with the
  OAuth token Claude Code stores in ~/.claude/.credentials.json. The token is never
  refreshed here (that would rotate Claude Code's own credentials); if it has expired
  the sample is skipped until Claude Code refreshes it.
- Codex: the rate_limits block Codex writes into its session files in ~/.codex/sessions
  after every turn (from any codex use on this PC, harness runs included).
- Call outcomes from harness runs: a limit error blocks that provider until its reset.

Forecast per window: burn rate from the samples in the current window (least squares),
falling back to the window average; projects usage at reset and the time it hits 100%.
"""
import glob
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

from . import db

HOME = os.path.expanduser("~")
CLAUDE_CREDS = os.path.join(HOME, ".claude", ".credentials.json")
CODEX_AUTH = os.path.join(HOME, ".codex", "auth.json")
CODEX_SESSIONS = os.path.join(HOME, ".codex", "sessions")
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
POLL_S = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_samples (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, provider TEXT NOT NULL, window TEXT NOT NULL,
  window_minutes INTEGER, used_percent REAL NOT NULL, resets_at REAL, source TEXT
);
CREATE INDEX IF NOT EXISTS usage_samples_pw ON usage_samples(provider, window, ts);
CREATE TABLE IF NOT EXISTS provider_events (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, provider TEXT NOT NULL, ok INTEGER NOT NULL,
  error TEXT NOT NULL DEFAULT '', blocked_until REAL
);
"""

WINDOW_MINUTES = {"five_hour": 300, "seven_day": 10080, "seven_day_opus": 10080, "seven_day_sonnet": 10080,
                  "seven_day_oauth_apps": 10080}
LIMIT_RE = re.compile(r"(usage limit|rate limit|limit reached|hit your limit|quota|too many requests|429)", re.I)

_last_poll = {"claude": {"ts": 0, "error": ""}, "codex": {"ts": 0, "error": ""}}


def init():
    con = db.connect()
    con.executescript(SCHEMA)
    con.commit()
    con.close()


def _iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---- login state ------------------------------------------------------------

def login_state():
    out = {}
    try:
        with open(CLAUDE_CREDS) as f:
            o = json.load(f).get("claudeAiOauth") or {}
        exp = (o.get("expiresAt") or 0) / 1000
        out["claude"] = {"logged_in": bool(o.get("accessToken")), "plan": o.get("subscriptionType") or "",
                         "tier": o.get("rateLimitTier") or "", "token_expires": exp}
    except (OSError, ValueError):
        out["claude"] = {"logged_in": False, "plan": "", "tier": "", "token_expires": 0}
    try:
        with open(CODEX_AUTH) as f:
            a = json.load(f)
        out["codex"] = {"logged_in": bool(a.get("tokens")) and a.get("auth_mode") == "chatgpt",
                        "plan": a.get("auth_mode") or "", "tier": "", "token_expires": 0}
    except (OSError, ValueError):
        out["codex"] = {"logged_in": False, "plan": "", "tier": "", "token_expires": 0}
    return out


# ---- sampling ---------------------------------------------------------------

def _store(con, provider, rows, source):
    now = time.time()
    con.executemany(
        "INSERT INTO usage_samples(ts,provider,window,window_minutes,used_percent,resets_at,source) VALUES(?,?,?,?,?,?,?)",
        [(now, provider, w, wm, up, ra, source) for (w, wm, up, ra) in rows])
    con.commit()


def sample_claude(con):
    try:
        with open(CLAUDE_CREDS) as f:
            o = json.load(f).get("claudeAiOauth") or {}
    except (OSError, ValueError) as e:
        raise RuntimeError(f"no Claude login: {e}")
    if (o.get("expiresAt") or 0) / 1000 < time.time():
        raise RuntimeError("Claude token expired; waits for Claude Code to refresh it")
    req = urllib.request.Request(CLAUDE_USAGE_URL, headers={
        "Authorization": "Bearer " + o["accessToken"], "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json", "User-Agent": "mdh"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    rows, seen = [], set()
    # Preferred: the "limits" list (what /usage draws). Names: weekly_all, weekly_scoped:<model>, session...
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict) or lim.get("percent") is None:
            continue
        name = lim.get("kind") or "limit"
        scope = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        if scope:
            name = f"{name}:{scope}"
        wm = 10080 if (lim.get("group") == "weekly" or "week" in name) else 300
        pct = lim.get("percent_precise", lim.get("percent"))
        rows.append((name, wm, float(pct), _iso(lim.get("resets_at"))))
        seen.add(lim.get("group"))
    # Fallback for older responses: top-level five_hour / seven_day* blocks.
    if not rows:
        for k, v in data.items():
            if k in WINDOW_MINUTES and isinstance(v, dict) and v.get("utilization") is not None:
                rows.append((k, WINDOW_MINUTES[k], float(v["utilization"]), _iso(v.get("resets_at"))))
    if not any(r[0].startswith(("five_hour", "session")) for r in rows):
        fh = data.get("five_hour")
        if isinstance(fh, dict) and fh.get("utilization") is not None:
            rows.append(("five_hour", 300, float(fh["utilization"]), _iso(fh.get("resets_at"))))
    if not rows:
        raise RuntimeError("usage endpoint returned no windows")
    _store(con, "claude", rows, "usage-endpoint")


def sample_codex(con):
    files = sorted(glob.glob(os.path.join(CODEX_SESSIONS, "*", "*", "*", "*.jsonl")), key=os.path.getmtime,
                   reverse=True)[:5]
    for path in files:
        mtime = os.path.getmtime(path)
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 400_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            rl = _find(ev, "rate_limits")
            if not isinstance(rl, dict):
                continue
            rows = []
            for name in ("primary", "secondary"):
                w = rl.get(name)
                if isinstance(w, dict) and w.get("used_percent") is not None:
                    wm = int(w.get("window_minutes") or 0)
                    label = "five_hour" if wm == 300 else "seven_day" if wm == 10080 else f"{name}_{wm}m"
                    ra = w.get("resets_at")
                    if ra is None and w.get("resets_in_seconds") is not None:
                        ra = mtime + float(w["resets_in_seconds"])
                    rows.append((label, wm, float(w["used_percent"]), float(ra) if ra else None))
            if rows:
                # A session file reports usage as of when it was written; don't re-store an old reading.
                last = con.execute("SELECT MAX(ts) FROM usage_samples WHERE provider='codex' AND source=?",
                                   ("session:" + os.path.basename(path),)).fetchone()[0]
                if last is None or mtime > last:
                    con.executemany(
                        "INSERT INTO usage_samples(ts,provider,window,window_minutes,used_percent,resets_at,source)"
                        " VALUES(?,?,?,?,?,?,?)",
                        [(mtime, "codex", w, wm, up, ra, "session:" + os.path.basename(path)) for (w, wm, up, ra) in rows])
                    con.commit()
                return
    raise RuntimeError("no Codex session with rate limits found yet")


def _find(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, key)
            if r is not None:
                return r
    return None


def poll_once():
    con = db.connect()
    for name, fn in (("claude", sample_claude), ("codex", sample_codex)):
        try:
            fn(con)
            _last_poll[name] = {"ts": time.time(), "error": ""}
        except urllib.error.HTTPError as e:
            _last_poll[name] = {"ts": time.time(), "error": f"HTTP {e.code}"}
        except Exception as e:  # sampling must never stop the poller
            _last_poll[name] = {"ts": time.time(), "error": str(e)[:300]}
    con.execute("DELETE FROM usage_samples WHERE ts < ?", (time.time() - 35 * 86400,))
    con.commit()
    con.close()


def start():
    init()

    def loop():
        while True:
            poll_once()
            time.sleep(POLL_S)
    threading.Thread(target=loop, daemon=True, name="usage").start()


# ---- call outcomes ----------------------------------------------------------

def record_call(provider, ok, error=""):
    blocked = None
    if not ok and LIMIT_RE.search(error or ""):
        blocked = _next_reset(provider) or time.time() + 1800
    con = db.connect()
    con.execute("INSERT INTO provider_events(ts,provider,ok,error,blocked_until) VALUES(?,?,?,?,?)",
                (time.time(), provider, 1 if ok else 0, (error or "")[:500], blocked))
    con.commit()
    con.close()


def _next_reset(provider):
    con = db.connect()
    rows = con.execute("SELECT resets_at, used_percent FROM usage_samples WHERE provider=? AND ts > ? "
                       "ORDER BY ts DESC LIMIT 6", (provider, time.time() - 86400)).fetchall()
    con.close()
    full = [r["resets_at"] for r in rows if r["resets_at"] and r["used_percent"] >= 95 and r["resets_at"] > time.time()]
    return max(full) if full else None


# ---- forecast ---------------------------------------------------------------

def _forecast_window(samples, wm, now, history_rows=None):
    """samples: [(ts, used, resets_at)] for the current window instance, newest last.
    history_rows: all readings of this window over the lookback, across resets.

    Burn rate, in order of preference:
    1. observed: positive increases between consecutive readings over the lookback (2h for a
       5-hour window, 24h for a weekly one), divided by the time they cover; resets are skipped.
    2. window average (used / time since the window started), only once 15% of the window has passed.
    Otherwise no forecast ("too early in this window")."""
    ts, used, resets = samples[-1]
    start = (resets - wm * 60) if resets else None
    lookback = 2 * 3600 if wm <= 300 else 24 * 3600
    min_span = 900 if wm <= 300 else 3600
    rate, basis = None, ""
    rows = [r for r in (history_rows or samples) if now - r[0] <= lookback]
    if len(rows) >= 2 and rows[-1][0] - rows[0][0] >= min_span:
        inc = 0.0
        for (t0, u0, r0), (t1, u1, r1) in zip(rows, rows[1:]):
            same = r0 and r1 and abs(r0 - r1) < 90
            if same and u1 > u0:
                inc += u1 - u0
            elif not same and u1 > 0 and r1:
                inc += u1  # new window began between readings: count what it has used so far
        rate = inc / ((rows[-1][0] - rows[0][0]) / 3600)
        basis = f"observed over the last {round((rows[-1][0] - rows[0][0]) / 3600, 1)}h"
    elif start and ts - start >= 0.15 * wm * 60:
        rate = used / ((ts - start) / 3600)
        basis = "average since this window started"
    out = {"used_percent": round(used, 1), "resets_at": resets, "as_of": ts,
           "rate_per_hour": round(rate, 2) if rate is not None else None,
           "basis": basis or "too early in this window", "projected_at_reset": None, "full_at": None}
    if rate is not None and resets:
        hrs_left = max(0.0, (resets - now) / 3600)
        out["projected_at_reset"] = round(min(100.0, used + rate * hrs_left), 1)
        if rate > 0 and used < 100:
            full = now + (100 - used) / rate * 3600
            if full < resets:
                out["full_at"] = full
    return out


def snapshot():
    now = time.time()
    logins = login_state()
    con = db.connect()
    out = {}
    for prov in ("claude", "codex"):
        windows = {}
        for (w,) in con.execute("SELECT DISTINCT window FROM usage_samples WHERE provider=? AND ts > ?",
                                (prov, now - 8 * 86400)):
            rows = con.execute("SELECT ts, used_percent, resets_at, window_minutes FROM usage_samples "
                               "WHERE provider=? AND window=? AND ts > ? ORDER BY ts", (prov, w, now - 8 * 86400)).fetchall()
            last = rows[-1]
            wm = last["window_minutes"] or WINDOW_MINUTES.get(w, 300)
            # keep only readings from the same window instance (same reset time, within a minute)
            same = [(r["ts"], r["used_percent"], r["resets_at"]) for r in rows
                    if r["resets_at"] and last["resets_at"] and abs(r["resets_at"] - last["resets_at"]) < 90]
            if not same:
                same = [(last["ts"], last["used_percent"], last["resets_at"])]
            f = _forecast_window(same, wm, now, [(r["ts"], r["used_percent"], r["resets_at"]) for r in rows])
            if f["resets_at"] and f["resets_at"] < now:
                f.update(used_percent=0.0, note="window has reset since the last reading",
                         projected_at_reset=None, full_at=None)
            f["window_minutes"] = wm
            windows[w] = f
        ev = con.execute("SELECT ts, ok, error, blocked_until FROM provider_events WHERE provider=? ORDER BY ts DESC LIMIT 1",
                         (prov,)).fetchone()
        calls_24h = con.execute("SELECT COUNT(*), SUM(ok) FROM provider_events WHERE provider=? AND ts > ?",
                                (prov, now - 86400)).fetchone()
        blocked_until = ev["blocked_until"] if ev and ev["blocked_until"] and ev["blocked_until"] > now else None
        maxed = [w for w, f in windows.items() if f["used_percent"] >= 99.5]
        reasons = []
        if not logins[prov]["logged_in"]:
            reasons.append("not logged in")
        if blocked_until:
            reasons.append("limit hit on last call")
        if maxed:
            reasons.append("at limit: " + ", ".join(maxed))
        risk = max([f["used_percent"] for f in windows.values()] or [0.0])
        proj = max([f["projected_at_reset"] or f["used_percent"] for f in windows.values()] or [0.0])
        out[prov] = {
            "available": not reasons, "reasons": reasons, "login": logins[prov], "windows": windows,
            "blocked_until": blocked_until, "highest_used": risk, "highest_projected": proj,
            "last_call": dict(ev) if ev else None,
            "calls_24h": calls_24h[0] or 0, "ok_24h": calls_24h[1] or 0,
            "last_poll": _last_poll[prov],
        }
    con.close()
    return out


def preferred_order(configured):
    """Available providers first, then the one with the most headroom (lowest projected peak)."""
    snap = snapshot()

    def key(p):
        s = snap.get(p)
        if not s:
            return (1, 999, configured.index(p))
        return (0 if s["available"] else 1, s["highest_projected"], configured.index(p))
    return sorted(configured, key=key), snap


def history(provider, window, hours=48):
    con = db.connect()
    rows = con.execute("SELECT ts, used_percent, resets_at FROM usage_samples WHERE provider=? AND window=? AND ts > ? "
                       "ORDER BY ts", (provider, window, time.time() - hours * 3600)).fetchall()
    con.close()
    return [dict(r) for r in rows]
