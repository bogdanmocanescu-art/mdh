"""Scenario runs: pick files, call providers, store answers and edit proposals."""
import difflib
import fnmatch
import json
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import db, providers

EDIT_PROTOCOL = (
    "\n\n---\nOutput rules: if the file needs no change, reply with exactly NO_CHANGE. Otherwise reply with the "
    "complete revised file, nothing before or after it, between a line <<<FILE and a line FILE>>>."
)

_q = queue.Queue()
_cancel = {}
_lock = threading.Lock()


def resolve_files(con, scenario, run_input, cap):
    sel = json.loads(scenario["selector"] or "{}")
    limit = min(int(sel.get("limit") or 50), cap)
    if sel.get("paths"):
        # only files in the index: a scenario can't be used to read anything else on the disk
        return [p for p in sel["paths"] if isinstance(p, str)
                and con.execute("SELECT 1 FROM files WHERE path=? AND missing=0", (p,)).fetchone()
                and os.path.isfile(p)][:limit]
    q = sel.get("query") or ""
    any_term = False
    if not q and scenario["mode"] == "ask":
        q, any_term = run_input, True
    glob = sel.get("glob") or ""
    fetch = limit if not glob else max(limit * 20, 2000)
    _total, rows = db.search_files(con, q=q, prefix=sel.get("prefix") or "", tag=sel.get("tag") or "",
                                   sort="rank" if q else "mtime", limit=fetch, any_term=any_term)
    paths = [r["path"] for r in rows]
    if glob:
        paths = [p for p in paths if fnmatch.fnmatch(p, glob)]
    return paths[:limit]


def render(tpl, **kv):
    out = tpl
    for k, v in kv.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def _read(path, cap):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read(cap + 1)
    return text[:cap], len(text) > cap


def files_block(paths, max_chars):
    parts, used, skipped = [], 0, 0
    for p in paths:
        try:
            text, _ = _read(p, max_chars)
        except OSError:
            continue
        chunk = f"=== FILE: {p} ===\n{text}\n=== END FILE ===\n"
        if used + len(chunk) > max_chars:
            skipped += 1
            continue
        parts.append(chunk)
        used += len(chunk)
    note = f"\n({skipped} more matching files left out to stay within the size limit.)\n" if skipped else ""
    return "".join(parts) + note


def parse_edit(text):
    t = text.strip()
    if t == "NO_CHANGE" or t.startswith("NO_CHANGE"):
        return None
    start = t.find("<<<FILE")
    end = t.rfind("FILE>>>")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("answer did not follow the <<<FILE ... FILE>>> format")
    body = t[start + len("<<<FILE"):end]
    if body.startswith("\n"):
        body = body[1:]
    return body


def submit(scenario_id, run_input):
    con = db.connect()
    sc = con.execute("SELECT * FROM scenarios WHERE id=?", (scenario_id,)).fetchone()
    if not sc:
        con.close()
        raise ValueError("scenario not found")
    cur = con.execute(
        "INSERT INTO runs(scenario_id,scenario_name,mode,input,status,created_at) VALUES(?,?,?,?,?,?)",
        (sc["id"], sc["name"], sc["mode"], run_input or "", "queued", time.time()),
    )
    rid = cur.lastrowid
    con.commit()
    con.close()
    _cancel[rid] = threading.Event()
    _q.put(rid)
    return rid


def cancel(run_id):
    ev = _cancel.get(run_id)
    if ev:
        ev.set()
    con = db.connect()
    con.execute("UPDATE runs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'",
                (time.time(), run_id))
    con.commit()
    con.close()


def _do_item(run_id, item_id, path, sc, run_input, ev):
    cfg = db.load_config()
    con = db.connect()
    try:
        if ev.is_set():
            con.execute("UPDATE run_items SET status='cancelled' WHERE id=?", (item_id,))
            return
        con.execute("UPDATE run_items SET status='running' WHERE id=?", (item_id,))
        con.commit()
        st = os.stat(path)
        limit = int(cfg["edit_max_chars"]) if sc["mode"] == "edit" else 200_000
        content, cut = _read(path, limit)
        if cut and sc["mode"] == "edit":
            con.execute("UPDATE run_items SET status='skipped', error=? WHERE id=?",
                        (f"file over {limit} characters, too large for a full-file edit", item_id))
            return
        prompt = render(sc["prompt"], input=run_input, path=path, content=content, files="")
        if sc["mode"] == "edit":
            prompt += EDIT_PROTOCOL
        used, text = providers.call(sc["provider"], prompt, sc["model"], ev)
        if sc["mode"] == "edit":
            try:
                new = parse_edit(text)
            except ValueError as e:
                con.execute("UPDATE run_items SET status='error', provider=?, output=?, error=? WHERE id=?",
                            (used, text[-4000:], str(e), item_id))
                return
            if new is None or new == content:
                con.execute("UPDATE run_items SET status='no_change', provider=? WHERE id=?", (used, item_id))
            else:
                con.execute("UPDATE run_items SET status='proposed', provider=?, proposed=?, base_mtime=?, "
                            "base_size=? WHERE id=?", (used, new, st.st_mtime, st.st_size, item_id))
        else:
            con.execute("UPDATE run_items SET status='done', provider=?, output=? WHERE id=?", (used, text, item_id))
    except providers.ProviderError as e:
        con.execute("UPDATE run_items SET status=?, error=? WHERE id=?",
                    ("cancelled" if str(e) == "cancelled" else "error", str(e), item_id))
    except OSError as e:
        con.execute("UPDATE run_items SET status='error', error=? WHERE id=?", (str(e), item_id))
    finally:
        con.execute("UPDATE runs SET done=done+1 WHERE id=?", (run_id,))
        con.commit()
        con.close()


def _execute(run_id):
    con = db.connect()
    run = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["status"] != "queued":
        con.close()
        return
    ev = _cancel.setdefault(run_id, threading.Event())
    con.execute("UPDATE runs SET status='running' WHERE id=?", (run_id,))
    con.commit()
    sc = con.execute("SELECT * FROM scenarios WHERE id=?", (run["scenario_id"],)).fetchone()
    cfg = db.load_config()
    try:
        if not sc:
            raise ValueError("scenario was deleted")
        paths = resolve_files(con, sc, run["input"], int(cfg["max_files_per_run"]))
        if sc["mode"] == "ask":
            con.execute("UPDATE runs SET total=? WHERE id=?", (len(paths), run_id))
            con.executemany("INSERT INTO run_items(run_id,path,status) VALUES(?,?,'context')",
                            [(run_id, p) for p in paths])
            con.commit()
            prompt = render(sc["prompt"], input=run["input"], files=files_block(paths, 400_000), path="", content="")
            used, text = providers.call(sc["provider"], prompt, sc["model"], ev)
            con.execute("UPDATE runs SET status='done', provider_used=?, output=?, done=total, finished_at=? WHERE id=?",
                        (used, text, time.time(), run_id))
        else:
            ids = []
            for p in paths:
                ids.append((con.execute("INSERT INTO run_items(run_id,path) VALUES(?,?)", (run_id, p)).lastrowid, p))
            con.execute("UPDATE runs SET total=? WHERE id=?", (len(paths), run_id))
            con.commit()
            with ThreadPoolExecutor(max_workers=max(1, int(cfg["workers"]))) as pool:
                for iid, p in ids:
                    pool.submit(_do_item, run_id, iid, p, sc, run["input"], ev)
            items = con.execute("SELECT path,status,provider,output,error FROM run_items WHERE run_id=? ORDER BY id",
                                (run_id,)).fetchall()
            used = sorted({i["provider"] for i in items if i["provider"]})
            report = ""
            if sc["mode"] == "per_file":
                report = "\n\n".join(f"## {i['path']}\n\n{i['output'] or '(' + i['status'] + ': ' + i['error'] + ')'}"
                                     for i in items)
            counts = {}
            for i in items:
                counts[i["status"]] = counts.get(i["status"], 0) + 1
            summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
            status = "cancelled" if ev.is_set() else "done"
            con.execute("UPDATE runs SET status=?, provider_used=?, output=?, error=?, finished_at=? WHERE id=?",
                        (status, ",".join(used), report, summary, time.time(), run_id))
    except providers.ProviderError as e:
        con.execute("UPDATE runs SET status=?, error=?, finished_at=? WHERE id=?",
                    ("cancelled" if str(e) == "cancelled" else "error", str(e), time.time(), run_id))
    except Exception as e:  # keep the worker alive; the error is shown on the run
        con.execute("UPDATE runs SET status='error', error=?, finished_at=? WHERE id=?",
                    (f"{type(e).__name__}: {e}", time.time(), run_id))
    con.commit()
    con.close()


def _worker():
    while True:
        rid = _q.get()
        try:
            _execute(rid)
        finally:
            _cancel.pop(rid, None)


def start():
    con = db.connect()
    con.execute("UPDATE runs SET status='interrupted', finished_at=? WHERE status IN ('queued','running')",
                (time.time(),))
    con.execute("UPDATE run_items SET status='interrupted' WHERE status IN ('queued','running')")
    con.commit()
    con.close()
    threading.Thread(target=_worker, daemon=True, name="runner").start()


# ---- applying edits -------------------------------------------------------

BACKUPS = os.path.join(db.DATA, "backups")


class Conflict(Exception):
    pass


WRITABLE_EXT = (".md", ".markdown")


def checked_target(con, path):
    """The file a web edit may write: an absolute, normalised path with no symlink in it and no part starting
    with a dot, ending in .md or .markdown, that is in the index (not missing) and is a regular file.
    Raises PermissionError otherwise."""
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.normpath(path) != path:
        raise PermissionError("not an absolute, normalised path")
    if not path.lower().endswith(WRITABLE_EXT):
        raise PermissionError("only Markdown files (.md, .markdown) can be written from the web app")
    if any(part.startswith(".") for part in path.split("/")[1:]):
        raise PermissionError("files under a dot-folder or named with a leading dot can't be written from the web app")
    if os.path.realpath(path) != path:
        raise PermissionError("the path goes through a symlink")
    if not con.execute("SELECT 1 FROM files WHERE path=? AND missing=0", (path,)).fetchone():
        raise PermissionError("only indexed files can be written")
    import stat as _stat
    try:
        if not _stat.S_ISREG(os.lstat(path).st_mode):
            raise PermissionError("not a regular file")
    except FileNotFoundError:
        raise PermissionError("the file is gone")
    return path


def backup(path):
    """Copy to data/backups/<time>/<absolute path>.bak, mode 0600; never outside the backups folder."""
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise PermissionError("backup needs an absolute, normalised path")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = os.path.realpath(BACKUPS)
    dest = os.path.normpath(os.path.join(root, stamp, path.lstrip("/")) + ".bak")
    if not dest.startswith(root + os.sep):
        raise PermissionError("backup path escapes the backups folder")
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with open(path, "rb") as src, os.fdopen(fd, "wb") as out:
        out.write(src.read())
    return dest


def write_file(path, content, base_mtime=None, base_size=None):
    """Backs up the current file, then writes. Refuses if it changed since it was read."""
    with _lock:
        st = os.stat(path)
        if base_mtime is not None and (abs(st.st_mtime - float(base_mtime)) > 1e-6 or
                                       (base_size is not None and st.st_size != int(base_size))):
            raise Conflict("file changed on disk since it was read; reload it")
        bak = backup(path)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        con = db.connect()
        db.index_one(con, path, int(db.load_config()["max_file_bytes"]))
        con.close()
        return bak


def unified(path, old, new):
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        fromfile=path + " (now)", tofile=path + " (proposed)", n=3))
