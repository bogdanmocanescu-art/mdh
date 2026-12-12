"""What changed in the folder during a turn, so each model hears about the other's edits.

Two sources:
- tool events (Edit/Write paths, shell commands, Codex file changes), which say who did what;
- a before/after check of the folder, which also catches files changed by shell commands.
  In a git repo: `git status --porcelain` plus the content of every dirty or untracked file before the
  turn, so the diff is exactly this turn's change (a file clean before is diffed against HEAD).
  Outside git: a capped mtime/size walk of the folder; a diff needs an earlier copy, which mdh keeps for
  files it has seen change before; otherwise the current head of the file is shown.
"""
import difflib
import os
import subprocess
import time
from collections import OrderedDict

from .redact import is_sensitive, redact

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".cache", ".mypy_cache",
             ".pytest_cache", ".tox", ".next", "dist", "build", "target", ".gradle", ".idea", ".terraform",
             "site-packages", ".npm", ".nvm", ".cargo", ".rustup", "snap", ".local", ".mozilla", ".config"}
# The CLIs' own state files change on every call; they are not the user's work.
IGNORE_FILES = (".claude.json", ".claude.json.backup", ".bash_history", ".python_history", ".lesshst",
                ".viminfo", ".wget-hsts")
SKIP_DIRS |= {".claude", ".codex"}
MAX_FILES = 20000
MAX_SECONDS = 2.0
MAX_STATUS = 5000
TEXT_CAP = 200_000          # bytes of one file kept for a diff
KEEP_TOTAL = 4_000_000      # bytes of dirty-file content kept per snapshot
PER_FILE = 2000             # chars of diff per file in a handoff
TOTAL = 8000                # chars of diff per handoff


def _git(cwd, *args, timeout=20):
    r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[:300])
    return r.stdout


def git_root(cwd):
    try:
        return _git(cwd, "rev-parse", "--show-toplevel").decode().strip() or None
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None


def read_text(path, cap=TEXT_CAP):
    """File text, or None for a binary, unreadable or missing file. Over the cap: the first cap bytes."""
    try:
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None
    return raw[:cap].decode("utf-8", "replace")


def _stat(path):
    try:
        st = os.lstat(path)
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


class ContentCache(OrderedDict):
    """Earlier copies of files (dir mode), least recently used dropped beyond max_bytes."""

    def __init__(self, max_bytes=4_000_000):
        super().__init__()
        self.max_bytes = max_bytes
        self.size = 0

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
            return OrderedDict.__getitem__(self, key)
        return default

    def __setitem__(self, key, value):
        if key in self:
            self.size -= len(OrderedDict.__getitem__(self, key))
        OrderedDict.__setitem__(self, key, value)
        self.move_to_end(key)
        self.size += len(value)
        while self.size > self.max_bytes and len(self) > 1:
            _k, v = self.popitem(last=False)
            self.size -= len(v)

    def copy(self):
        c = ContentCache(self.max_bytes)
        for k, v in self.items():
            c[k] = v
        return c


NO_ROOT = ""


def snapshot(cwd, max_files=MAX_FILES, max_seconds=MAX_SECONDS, root=None):
    """root: the git root if the caller already knows it (NO_ROOT for "not a repo"), saving a git call."""
    if root is None:
        root = git_root(cwd)
    if root:
        try:
            return _git_snapshot(root)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            pass
    return _dir_snapshot(cwd, max_files, max_seconds)


def _git_snapshot(root):
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    status, capped = {}, False
    parts = raw.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC":  # rename/copy: the next field is the old path
            i += 1
        if len(status) >= MAX_STATUS:
            capped = True
            break
        status[path] = code
    stat, content, kept = {}, {}, 0
    for path in status:
        full = os.path.join(root, path)
        stat[path] = _stat(full)
        if kept < KEEP_TOTAL and stat[path] and stat[path][1] <= TEXT_CAP and not is_sensitive(path):
            txt = read_text(full)
            if txt is not None:
                content[path] = txt
                kept += len(txt)
    return {"kind": "git", "root": root, "status": status, "stat": stat, "content": content,
            "capped": capped, "ts": time.time()}


def _dir_snapshot(cwd, max_files, max_seconds):
    stat, capped = {}, False
    deadline = time.monotonic() + max_seconds
    stack = [cwd]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name not in SKIP_DIRS:
                                stack.append(e.path)
                            continue
                        if not e.is_file(follow_symlinks=False) or e.name.startswith(IGNORE_FILES):
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    stat[os.path.relpath(e.path, cwd)] = [st.st_mtime_ns, st.st_size]
                    if len(stat) >= max_files or time.monotonic() > deadline:
                        capped = True
                        stack = []
                        break
        except OSError:
            continue
    return {"kind": "dir", "root": cwd, "stat": stat, "content": {}, "capped": capped, "ts": time.time()}


def changed_paths(before, after):
    """Paths that differ between two snapshots of the same folder: (path, how) with how in
    added / modified / deleted. Sorted by path."""
    if not before or not after or before.get("kind") != after.get("kind") or before.get("root") != after.get("root"):
        return []
    out = {}
    if after["kind"] == "git":
        bs, as_ = before["status"], after["status"]
        for p in set(bs) | set(as_):
            b, a = bs.get(p), as_.get(p)
            if b == a and before["stat"].get(p) == after["stat"].get(p):
                continue
            if a is None:
                # clean now: reverted, committed, or deleted-and-committed
                out[p] = "deleted" if not os.path.exists(os.path.join(after["root"], p)) else "modified"
            elif "D" in a:
                out[p] = "deleted"
            elif b is None and a in ("??", "A ", "AM"):
                out[p] = "added"
            else:
                out[p] = "modified"
    else:
        bs, as_ = before["stat"], after["stat"]
        for p in set(bs) | set(as_):
            if bs.get(p) == as_.get(p):
                continue
            # a capped walk may simply not have reached a path: only trust presence when not capped
            if p not in as_:
                if after.get("capped"):
                    continue
                out[p] = "deleted"
            elif p not in bs:
                if before.get("capped"):
                    continue
                out[p] = "added"
            else:
                out[p] = "modified"
    return sorted(out.items())


def _old_text(before, path, cache):
    """The file's text before the turn, or None when no earlier copy is known (also on any git error: a
    file that is not known is never reported as new). Files that are new in this turn never get here."""
    if path in before.get("content", {}):
        return before["content"][path]
    if before["kind"] == "git":
        if path in before["status"]:
            return None  # dirty but too big or binary: no copy kept
        # clean before the turn, so it is in HEAD: check its size before reading it
        try:
            size = int(_git(before["root"], "cat-file", "-s", f"HEAD:{path}").strip() or -1)
            if size < 0 or size > TEXT_CAP:
                return None
            raw = _git(before["root"], "show", f"HEAD:{path}")
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return None
        if b"\0" in raw[:8192]:
            return None
        return raw.decode("utf-8", "replace")
    return cache.get(path) if cache is not None else None


def unified(path, old, new, limit=PER_FILE):
    """A unified diff, secrets masked before it is cut to the limit (so a cut never leaves half a secret)."""
    d = "".join(difflib.unified_diff((old or "").splitlines(True), (new or "").splitlines(True),
                                     fromfile=f"a/{path}", tofile=f"b/{path}", n=2))
    return clip(redact(d), limit, f"diff of {path} truncated; read the file")


def clip(text, limit, note):
    if len(text) <= limit:
        return text
    return text[:limit].rstrip("\n") + f"\n[... {len(text) - limit} more chars: {note}]\n"


def build(before, after, cache=None, per_file=PER_FILE, total=TOTAL):
    """The turn's changes: {"files": [{"path", "how", "diff"}], "capped", "truncated"}.
    cache (dir mode): earlier copies of files, updated in place with the new contents."""
    files, used, truncated = [], 0, False
    for path, how in changed_paths(before, after):
        full = os.path.join(after["root"], path)
        if is_sensitive(path):
            files.append({"path": path, "how": how, "diff": f"{how} (contents withheld: a credentials file)\n"})
            continue
        if used >= total:
            # budget used up: list the file, read and diff nothing more
            files.append({"path": path, "how": how,
                          "diff": "(diff left out: the handoff's diff budget is used up; read the file)\n"})
            truncated = True
            continue
        new = "" if how == "deleted" else read_text(full)
        if new is None and how != "deleted":
            diff = "(binary or unreadable file)\n"
        else:
            old = "" if how == "added" else _old_text(before, path, cache)
            if old is None:
                diff = (f"(no earlier copy of {path} was kept, so no diff; current start of the file:)\n"
                        + clip(redact(new or ""), per_file // 2, "read the file"))
            else:
                diff = unified(path, old, new, per_file) or "(content unchanged; metadata only)\n"
        if used + len(diff) > total:
            diff = "(diff left out: the handoff's diff budget is used up; read the file)\n"
            truncated = True
            used = total          # used up: later files are listed without being read
        else:
            used += len(diff)
        files.append({"path": path, "how": how, "diff": diff})
        if cache is not None and new is not None and len(new) <= TEXT_CAP:
            cache[path] = new
    return {"files": files, "capped": bool(after.get("capped") or before.get("capped")), "truncated": truncated}


def persistable(snap):
    """A snapshot without file contents, to keep between runs."""
    if not snap:
        return None
    s = dict(snap)
    s["content"] = {}
    return s


def short_list(paths, n=4):
    paths = list(paths)
    if not paths:
        return ""
    shown = ", ".join(os.path.basename(p.rstrip("/")) or p for p in paths[:n])
    return shown + (f" (+{len(paths) - n} more)" if len(paths) > n else "")
