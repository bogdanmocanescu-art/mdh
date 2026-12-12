"""Walks the configured roots and keeps the .md index current.

Run as its own low-priority process: `ionice -c3 nice -n19 python3 -m mdh.indexer`.
Incremental: a file whose size and mtime are unchanged is not re-read.
"""
import os
import signal
import sys
import time

from . import db

_stop = False


def _on_term(signum, frame):
    global _stop
    _stop = True


def excluded_mounts(fstypes):
    out = set()
    try:
        with open("/proc/self/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[2] in fstypes:
                    out.add(parts[1].encode().decode("unicode_escape"))
    except OSError:
        pass
    return out


def walk(roots, exts, skip):
    """Yields (path, stat) for matching regular files. Symlinks are not followed."""
    stats = {"dirs": 0, "errors": 0}
    stack = [r.rstrip("/") or "/" for r in roots]
    while stack and not _stop:
        d = stack.pop()
        stats["dirs"] += 1
        try:
            it = os.scandir(d)
        except OSError:
            stats["errors"] += 1
            continue
        with it:
            for e in it:
                try:
                    if e.is_symlink():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if e.path not in skip:
                            stack.append(e.path)
                    elif e.name.lower().endswith(exts) and e.is_file(follow_symlinks=False):
                        yield e.path, e.stat(follow_symlinks=False), stats
                except OSError:
                    stats["errors"] += 1
    yield None, None, stats


def run():
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    cfg = db.load_config()
    con = db.connect()
    roots = cfg["roots"]
    exts = tuple(e.lower() for e in cfg["extensions"])
    skip = set(p.rstrip("/") for p in cfg["exclude_paths"]) | excluded_mounts(set(cfg["exclude_fstypes"]))
    skip.discard("/")
    max_bytes = int(cfg["max_file_bytes"])

    known = {r[0]: (r[1], r[2], r[3], r[4]) for r in con.execute("SELECT path,id,size,mtime,missing FROM files")}
    seen = set()
    c = {"seen": 0, "added": 0, "updated": 0, "removed": 0, "read_errors": 0}
    started = time.time()
    db.set_state(con, status="running", pid=os.getpid(), started=started, finished="", current="",
                 dirs=0, errors=0, **c)
    last_flush = time.time()
    pending = 0
    stats = {"dirs": 0, "errors": 0}
    for path, st, stats in walk(roots, exts, skip):
        if path is None:
            break
        seen.add(path)
        c["seen"] += 1
        old = known.get(path)
        if old and old[3] == 0 and old[1] == st.st_size and old[2] == st.st_mtime:
            pass
        else:
            try:
                body, trunc = db.read_text(path, max_bytes)
                db.upsert_file(con, path, st.st_size, st.st_mtime, db.title_of(path, body), body, 1 if trunc else 0)
                c["added" if not old else "updated"] += 1
                pending += 1
            except OSError:
                c["read_errors"] += 1
        if pending >= 500 or time.time() - last_flush > 2:
            con.commit()
            pending = 0
            last_flush = time.time()
            db.set_state(con, current=os.path.dirname(path), dirs=stats["dirs"], errors=stats["errors"], **c)
    con.commit()

    if not _stop:
        norm_roots = [r.rstrip("/") + "/" for r in roots]
        for path, (fid, _s, _m, missing) in known.items():
            if missing or path in seen:
                continue
            if any(path.startswith(r) for r in norm_roots) and not any(path.startswith(s + "/") for s in skip):
                db.mark_missing(con, fid)
                c["removed"] += 1
        con.commit()
    db.set_state(con, status="stopped" if _stop else "done", finished=time.time(), current="",
                 dirs=stats["dirs"], errors=stats["errors"], pid="", **c)
    con.close()


if __name__ == "__main__":
    os.umask(0o077)
    db.init()
    run()
    sys.exit(0)
