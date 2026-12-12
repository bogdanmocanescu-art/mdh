"""Local HTTP service: JSON API + the single-page UI. Binds 127.0.0.1 only.

Every /api call needs the X-MDH-Token header (the page carries it), and the Host header
must be localhost, so other web pages open in the browser cannot drive it.
"""
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import db, runner, usage, webopen

PORT = int(os.environ.get("MDH_PORT", "7788"))
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
TOKEN_PATH = os.path.join(db.DATA, "token")

_scan = {"proc": None}
_scan_lock = threading.Lock()


def token():
    db.ensure_data()
    try:
        fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    os.chmod(TOKEN_PATH, 0o600)
    with open(TOKEN_PATH) as f:
        return f.read().strip()


TOKEN = None   # the long-lived token in data/token, for local programs (rescan.py); the page never gets it

# Browser sessions: each login (one-time code from `mdh web`) gets its own token, valid SESSION_TTL seconds;
# only the newest MAX_SESSIONS are kept, so a token copied out of a browser does not last.
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 8
_sessions = {}
_sessions_lock = threading.Lock()


def new_session():
    tok = secrets.token_urlsafe(32)
    with _sessions_lock:
        now = time.time()
        for t in [t for t, exp in _sessions.items() if exp <= now]:
            del _sessions[t]
        _sessions[tok] = now + SESSION_TTL
        while len(_sessions) > MAX_SESSIONS:
            del _sessions[min(_sessions, key=_sessions.get)]
    return tok


def token_ok(given):
    if not given:
        return False
    ok = TOKEN is not None and secrets.compare_digest(given, TOKEN)
    now = time.time()
    with _sessions_lock:
        for t, exp in _sessions.items():
            if secrets.compare_digest(given, t) and exp > now:
                ok = True
    return ok


# ---- scanning ---------------------------------------------------------------

def scan_running():
    p = _scan["proc"]
    return p is not None and p.poll() is None


def start_scan():
    with _scan_lock:
        if scan_running():
            return False
        cmd = ["ionice", "-c3", "nice", "-n19", sys.executable, "-m", "mdh.indexer"]
        _scan["proc"] = subprocess.Popen(cmd, cwd=db.BASE, stdout=subprocess.DEVNULL,
                                         stderr=open(os.path.join(db.DATA, "indexer.log"), "a"))
        return True


def stop_scan():
    with _scan_lock:
        if scan_running():
            _scan["proc"].terminate()
            return True
        return False


def scheduler():
    while True:
        time.sleep(60)
        webopen.cleanup()   # login codes and redirect pages older than 2 minutes
        cfg = db.load_config()
        mins = int(cfg.get("rescan_minutes") or 0)
        if mins <= 0 or scan_running():
            continue
        con = db.connect()
        st = db.get_state(con)
        con.close()
        last = float(st.get("finished") or 0)
        if time.time() - last >= mins * 60:
            start_scan()


# ---- helpers ----------------------------------------------------------------

def indexed(con, path):
    return con.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()


class Handler(BaseHTTPRequestHandler):
    server_version = "mdh/1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _auth(self):
        return self._host_ok() and token_ok(self.headers.get("X-MDH-Token", ""))

    def _origin_ok(self):
        """A POST from a web page must come from this app itself (an absent Origin is a local program)."""
        o = self.headers.get("Origin")
        return o is None or o in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        u = urlparse(self.path)
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        if u.path in ("/", "/index.html"):
            # no token in the page: it logs in with the one-time code `mdh web` puts in the URL fragment
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if u.path == "/icon.svg":
            with open(os.path.join(STATIC, "icon.svg"), "rb") as f:
                return self._send(200, f.read(), "image/svg+xml")
        if not u.path.startswith("/api/") or not self._auth():
            return self._send(404 if not u.path.startswith("/api/") else 401, {"error": "not found or no token"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            return self._get(u.path, q)
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        u = urlparse(self.path)
        if not self._host_ok() or not self._origin_ok():
            return self._send(403, {"error": "bad host or origin"})
        if u.path == "/api/login":
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, {"error": "json only"})
            try:
                code = self._body().get("code")
            except ValueError:
                code = None
            if webopen.take_code(code):
                return self._send(200, {"token": new_session()})
            return self._send(401, {"error": "login code unknown, used or expired; run mdh web"})
        if not self._auth():
            return self._send(401, {"error": "no token"})
        try:
            return self._post(u.path, self._body())
        except runner.Conflict as e:
            return self._send(409, {"error": str(e)})
        except (ValueError, KeyError) as e:
            return self._send(400, {"error": str(e)})
        except PermissionError as e:
            return self._send(403, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    # ---- GET --------------------------------------------------------------
    def _get(self, path, q):
        con = db.connect()
        try:
            if path == "/api/stats":
                st = db.get_state(con)
                total = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE missing=0").fetchone()
                missing = con.execute("SELECT COUNT(*) FROM files WHERE missing=1").fetchone()[0]
                tags = {}
                for (t,) in con.execute("SELECT tags FROM files WHERE missing=0 AND tags != ''"):
                    for x in t.split(","):
                        if x:
                            tags[x] = tags.get(x, 0) + 1
                return self._send(200, {"files": total[0], "bytes": total[1], "missing": missing, "scan": st,
                                        "running": scan_running(),
                                        "tags": sorted(tags.items(), key=lambda kv: -kv[1])[:50]})
            if path == "/api/top":
                depth = max(1, min(6, int(q.get("depth", 3))))
                rows = con.execute("SELECT path FROM files WHERE missing=0").fetchall()
                agg = {}
                for (p,) in rows:
                    key = "/" + "/".join(p.strip("/").split("/")[:depth])
                    agg[key] = agg.get(key, 0) + 1
                return self._send(200, sorted(agg.items(), key=lambda kv: -kv[1])[:40])
            if path == "/api/files":
                per = max(1, min(200, int(q.get("per", 50))))
                page = max(1, int(q.get("page", 1)))
                total, rows = db.search_files(con, q=q.get("q", ""), prefix=q.get("prefix", ""), tag=q.get("tag", ""),
                                              missing=q.get("missing") == "1", sort=q.get("sort", "rank"),
                                              limit=per, offset=(page - 1) * per)
                return self._send(200, {"total": total, "page": page, "per": per, "rows": rows})
            if path == "/api/file":
                row = indexed(con, q["path"])
                if not row:
                    return self._send(404, {"error": "not in the index"})
                try:
                    st = os.stat(row["path"])
                    with open(row["path"], encoding="utf-8", errors="replace") as f:
                        content = f.read(5_000_000)
                    writable = os.access(row["path"], os.W_OK)
                except OSError as e:
                    return self._send(200, {"meta": dict(row), "error": str(e), "content": None})
                return self._send(200, {"meta": dict(row), "content": content, "mtime": st.st_mtime,
                                        "size": st.st_size, "writable": writable})
            if path == "/api/config":
                return self._send(200, db.load_config())
            if path == "/api/scenarios":
                rows = [dict(r) for r in con.execute("SELECT * FROM scenarios ORDER BY name")]
                for r in rows:
                    r["selector"] = json.loads(r["selector"] or "{}")
                return self._send(200, rows)
            if path == "/api/runs":
                per, page = 25, max(1, int(q.get("page", 1)))
                total = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                rows = [dict(r) for r in con.execute(
                    "SELECT id,scenario_name,mode,input,status,provider_used,total,done,error,created_at,finished_at "
                    "FROM runs ORDER BY id DESC LIMIT ? OFFSET ?", (per, (page - 1) * per))]
                return self._send(200, {"total": total, "page": page, "per": per, "rows": rows})
            if path == "/api/run":
                run = con.execute("SELECT * FROM runs WHERE id=?", (int(q["id"]),)).fetchone()
                if not run:
                    return self._send(404, {"error": "no such run"})
                items = [dict(r) for r in con.execute(
                    "SELECT id,path,status,provider,decision,error, length(output) AS out_len, "
                    "proposed IS NOT NULL AS has_proposal FROM run_items WHERE run_id=? ORDER BY id", (run["id"],))]
                return self._send(200, {"run": dict(run), "items": items})
            if path == "/api/item":
                it = con.execute("SELECT * FROM run_items WHERE id=?", (int(q["id"]),)).fetchone()
                if not it:
                    return self._send(404, {"error": "no such item"})
                d = dict(it)
                if it["proposed"] is not None:
                    try:
                        with open(it["path"], encoding="utf-8", errors="replace") as f:
                            now = f.read()
                        d["diff"] = runner.unified(it["path"], now, it["proposed"])
                        st = os.stat(it["path"])
                        d["stale"] = abs(st.st_mtime - (it["base_mtime"] or 0)) > 1e-6 or st.st_size != it["base_size"]
                    except OSError as e:
                        d["diff"], d["stale"] = f"(cannot read file: {e})", True
                return self._send(200, d)
            if path == "/api/usage":
                return self._send(200, usage.snapshot())
            if path == "/api/usage/history":
                return self._send(200, usage.history(q["provider"], q["window"], int(q.get("hours", 48))))
            return self._send(404, {"error": "unknown route"})
        finally:
            con.close()

    # ---- POST -------------------------------------------------------------
    def _post(self, path, b):
        con = db.connect()
        try:
            if path == "/api/scan/start":
                return self._send(200, {"started": start_scan()})
            if path == "/api/scan/stop":
                return self._send(200, {"stopped": stop_scan()})
            if path == "/api/config":
                cur = db.load_config()
                for k in db.LOCAL_ONLY_KEYS:
                    if k in b and b[k] != cur.get(k):
                        raise PermissionError(f"{k} can only be changed in {db.CONFIG_PATH}, not from the web app")
                return self._send(200, db.save_config({**cur, **{k: v for k, v in b.items()
                                                                 if k not in db.LOCAL_ONLY_KEYS}}))
            if path == "/api/file/save":
                target = runner.checked_target(con, b["path"])
                bak = runner.write_file(target, b["content"], b.get("base_mtime"), b.get("base_size"))
                return self._send(200, {"backup": bak})
            if path == "/api/file/meta":
                if not indexed(con, b["path"]):
                    raise ValueError("not in the index")
                tags = ",".join(sorted({t.strip().lower() for t in (b.get("tags") or "").split(",") if t.strip()}))
                con.execute("UPDATE files SET tags=?, note=? WHERE path=?", (tags, b.get("note", ""), b["path"]))
                con.commit()
                return self._send(200, {"tags": tags})
            if path == "/api/scenarios":
                if b.get("mode") not in ("ask", "per_file", "edit"):
                    raise ValueError("mode must be ask, per_file or edit")
                if b.get("provider", "auto") not in ("auto", "claude", "codex"):
                    raise ValueError("provider must be auto, claude or codex")
                if not (b.get("name") or "").strip() or not (b.get("prompt") or "").strip():
                    raise ValueError("name and prompt are required")
                sel = b.get("selector") or {}
                if isinstance(sel, str):
                    sel = json.loads(sel or "{}")
                if not re.fullmatch(r"[A-Za-z0-9._:=,\- ]*", b.get("model", "") or ""):
                    raise ValueError("model: letters, digits and . _ : = , - only")
                vals = (b["name"].strip(), b.get("description", ""), b["mode"], b.get("provider", "auto"),
                        b.get("model", ""), json.dumps(sel), b["prompt"], time.time())
                if b.get("id"):
                    con.execute("UPDATE scenarios SET name=?,description=?,mode=?,provider=?,model=?,selector=?,"
                                "prompt=?,updated_at=? WHERE id=?", vals + (int(b["id"]),))
                    sid = int(b["id"])
                else:
                    sid = con.execute("INSERT INTO scenarios(name,description,mode,provider,model,selector,prompt,"
                                      "updated_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)", vals + (time.time(),)).lastrowid
                con.commit()
                return self._send(200, {"id": sid})
            if path == "/api/scenarios/delete":
                con.execute("DELETE FROM scenarios WHERE id=?", (int(b["id"]),))
                con.commit()
                return self._send(200, {"ok": True})
            if path == "/api/preview":
                sc = con.execute("SELECT * FROM scenarios WHERE id=?", (int(b["scenario_id"]),)).fetchone()
                if not sc:
                    raise ValueError("scenario not found")
                cap = int(db.load_config()["max_files_per_run"])
                paths = runner.resolve_files(con, sc, b.get("input", ""), cap)
                calls = 1 if sc["mode"] == "ask" else len(paths)
                return self._send(200, {"count": len(paths), "calls": calls, "paths": paths[:30]})
            if path == "/api/runs":
                return self._send(200, {"id": runner.submit(int(b["scenario_id"]), b.get("input", ""))})
            if path == "/api/run/cancel":
                runner.cancel(int(b["id"]))
                return self._send(200, {"ok": True})
            if path == "/api/item/decide":
                it = con.execute("SELECT * FROM run_items WHERE id=?", (int(b["id"]),)).fetchone()
                if not it or it["proposed"] is None:
                    raise ValueError("no proposal on this item")
                if it["decision"]:
                    raise ValueError(f"already {it['decision']}")
                if b.get("decision") == "approve":
                    content = b.get("content") if b.get("content") is not None else it["proposed"]
                    target = runner.checked_target(con, it["path"])
                    bak = runner.write_file(target, content, it["base_mtime"], it["base_size"])
                    con.execute("UPDATE run_items SET decision='approved', error=? WHERE id=?",
                                ("backup: " + bak, it["id"]))
                    con.commit()
                    return self._send(200, {"backup": bak})
                con.execute("UPDATE run_items SET decision='rejected' WHERE id=?", (it["id"],))
                con.commit()
                return self._send(200, {"ok": True})
            if path == "/api/usage/poll":
                usage.poll_once()
                return self._send(200, usage.snapshot())
            return self._send(404, {"error": "unknown route"})
        finally:
            con.close()


def main():
    global TOKEN
    os.umask(0o077)
    db.init()
    usage.start()
    TOKEN = token()
    con = db.connect()
    st = db.get_state(con)
    if st.get("status") == "running":
        db.set_state(con, status="interrupted", pid="")
    con.close()
    runner.start()
    threading.Thread(target=scheduler, daemon=True, name="scheduler").start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"MDH (Model Dual Harness) web app on http://127.0.0.1:{PORT}", flush=True)
    try:
        srv.serve_forever()
    finally:
        stop_scan()


if __name__ == "__main__":
    main()
