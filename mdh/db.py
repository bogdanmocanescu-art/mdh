"""SQLite storage: file index (FTS5), scenarios, runs, run items, settings."""
import json
import os
import re
import sqlite3
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("MDH_DATA", os.path.join(BASE, "data"))
DB_PATH = os.path.join(DATA, "index.db")
CONFIG_PATH = os.path.join(DATA, "config.json")

DEFAULT_CONFIG = {
    "roots": ["/"],
    "extensions": [".md"],
    # Pseudo filesystems hold no real files. overlay = docker container views,
    # which duplicate files already indexed through /var/lib/docker.
    "exclude_paths": ["/proc", "/sys", "/dev"],
    "exclude_fstypes": [
        "proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "securityfs",
        "debugfs", "tracefs", "pstore", "bpf", "mqueue", "hugetlbfs", "configfs",
        "fusectl", "autofs", "binfmt_misc", "efivarfs", "overlay", "nsfs", "rpc_pipefs",
    ],
    "max_file_bytes": 2_000_000,
    "providers_order": ["claude", "codex"],
    "claude_bin": "claude",
    "codex_bin": "codex",
    "provider_timeout_s": 900,
    "workers": 1,
    "rescan_minutes": 0,
    "max_files_per_run": 500,
    "edit_max_chars": 60_000,
    # mdh terminal chat
    "chat_routing_rules": (
        "Claude: writing, planning, explaining, reviews, documentation, design, questions about ideas or text.\n"
        "Codex: heavy coding, debugging, running and fixing tests, refactors, build and shell work.\n"
        "Follow-ups (short replies, 'continue', 'yes', 'do it', questions about the last answer) stay on the "
        "model that gave the last answer."),
    "chat_classifier_model": "haiku",
    "chat_default_mode": "edit",
    "chat_claude_mcp": False,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY,
  path TEXT UNIQUE NOT NULL,
  size INTEGER, mtime REAL, title TEXT,
  tags TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  missing INTEGER NOT NULL DEFAULT 0,
  truncated INTEGER NOT NULL DEFAULT 0,
  indexed_at REAL
);
CREATE INDEX IF NOT EXISTS files_mtime ON files(mtime);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(path, title, body, tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS scan_state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS scenarios (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL CHECK (mode IN ('ask','per_file','edit')),
  provider TEXT NOT NULL DEFAULT 'auto', model TEXT NOT NULL DEFAULT '',
  selector TEXT NOT NULL DEFAULT '{}', prompt TEXT NOT NULL,
  created_at REAL, updated_at REAL
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  scenario_id INTEGER, scenario_name TEXT, mode TEXT, input TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL, provider_used TEXT NOT NULL DEFAULT '',
  output TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
  total INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
  created_at REAL, finished_at REAL
);
CREATE TABLE IF NOT EXISTS run_items (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL, path TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', provider TEXT NOT NULL DEFAULT '',
  output TEXT NOT NULL DEFAULT '', proposed TEXT,
  base_mtime REAL, base_size INTEGER,
  decision TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS run_items_run ON run_items(run_id);
"""

SEED_SCENARIOS = [
    {
        "name": "Ask my notes",
        "description": "Finds the most relevant files for your question and answers with file citations.",
        "mode": "ask",
        "selector": {"limit": 20},
        "prompt": (
            "Answer the question using only the markdown files below. Cite the file path for "
            "every claim. If the files do not answer it, say so.\n\nQuestion: {{input}}\n\n{{files}}"
        ),
    },
    {
        "name": "Summarise each file",
        "description": "One short summary per matched file, collected into one report.",
        "mode": "per_file",
        "selector": {"limit": 20},
        "prompt": (
            "Summarise this markdown file in at most 5 bullet points. Extra instruction: {{input}}\n\n"
            "Path: {{path}}\n\n{{content}}"
        ),
    },
    {
        "name": "Fix formatting and typos",
        "description": "Proposes a corrected version of each matched file. Nothing is written until you approve the diff.",
        "mode": "edit",
        "selector": {"limit": 10},
        "prompt": (
            "Fix spelling, grammar and broken markdown formatting in this file. Do not change meaning, "
            "facts, code blocks, links or front matter. Extra instruction: {{input}}\n\nPath: {{path}}\n\n{{content}}"
        ),
    },
]


# Settings that decide which programs run: editable in config.json by hand only, never over the web API.
# Also the index scope: what is indexed is what the web app may read and write, so widening it over the API
# (say to ~/.bashrc) would turn "edit an indexed file" into running code.
LOCAL_ONLY_KEYS = ("claude_bin", "codex_bin", "roots", "extensions", "exclude_paths", "chat_default_mode",
                   "chat_claude_mcp")


def ensure_data():
    """data/ holds the access token, the index of your files and chats: only you can read it."""
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    try:
        os.chmod(DATA, 0o700)
    except OSError:
        pass


def connect():
    ensure_data()
    con = sqlite3.connect(DB_PATH, timeout=60, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=60000")
    return con


def init():
    con = connect()
    con.executescript(SCHEMA)
    if con.execute("SELECT COUNT(*) FROM scenarios").fetchone()[0] == 0:
        now = time.time()
        for s in SEED_SCENARIOS:
            con.execute(
                "INSERT INTO scenarios(name,description,mode,provider,model,selector,prompt,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (s["name"], s["description"], s["mode"], "auto", "", json.dumps(s["selector"]), s["prompt"], now, now),
            )
    con.commit()
    con.close()
    load_config()


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    else:
        save_config(cfg)
    return cfg


def save_config(cfg):
    ensure_data()
    merged = dict(DEFAULT_CONFIG)
    merged.update({k: v for k, v in cfg.items() if k in DEFAULT_CONFIG})
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(merged, f, indent=2)
    os.replace(tmp, CONFIG_PATH)
    return merged


def get_state(con):
    return {r["key"]: r["value"] for r in con.execute("SELECT key,value FROM scan_state")}


def set_state(con, **kv):
    con.executemany(
        "INSERT INTO scan_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(k, str(v)) for k, v in kv.items()],
    )
    con.commit()


_FTS_SPECIAL = re.compile(r'["*():^]|\b(AND|OR|NOT|NEAR)\b')
_STOP = set(
    "the a an and or of to in on for with is are was were be been it this that what which who how why when "
    "where do does did can could should would my me i you your our we they them their from by at as about into "
    "there here have has had not no yes all any some".split()
)


def fts_query(q, any_term=False):
    """Plain words become quoted terms (AND, or OR when any_term). Text with FTS syntax passes through."""
    q = (q or "").strip()
    if not q:
        return ""
    if _FTS_SPECIAL.search(q) and not any_term:
        return q
    terms = [t for t in re.findall(r"[\w\-.]+", q, re.UNICODE) if t]
    if any_term:
        terms = [t for t in terms if len(t) >= 3 and t.lower() not in _STOP] or terms
    terms = ['"%s"' % t.replace('"', "") for t in terms]
    return (" OR " if any_term else " ").join(terms)


def search_files(con, q="", prefix="", tag="", missing=False, sort="rank", limit=50, offset=0, any_term=False):
    where, args = ["f.missing = ?"], [1 if missing else 0]
    if prefix:
        where.append("f.path LIKE ? ESCAPE '\\'")
        args.append(prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if tag:
        where.append("(',' || f.tags || ',') LIKE ?")
        args.append("%," + tag.strip() + ",%")
    order = {"mtime": "f.mtime DESC", "path": "f.path", "size": "f.size DESC"}.get(sort, "f.mtime DESC")
    cols = "f.id,f.path,f.size,f.mtime,f.title,f.tags,f.note,f.truncated"
    if q:
        fq = fts_query(q, any_term)
        sql_where = " AND ".join(where)
        base = f"FROM fts JOIN files f ON f.id = fts.rowid WHERE fts MATCH ? AND {sql_where}"
        if sort == "rank":
            order = "bm25(fts, 5.0, 10.0, 1.0)"
        try:
            total = con.execute(f"SELECT COUNT(*) {base}", [fq] + args).fetchone()[0]
            rows = con.execute(
                f"SELECT {cols}, snippet(fts, 2, '[[', ']]', ' … ', 14) AS snip {base} ORDER BY {order} LIMIT ? OFFSET ?",
                [fq] + args + [limit, offset],
            ).fetchall()
        except sqlite3.OperationalError:
            fq = fts_query(_FTS_SPECIAL.sub(" ", q), any_term)
            if not fq:
                return 0, []
            total = con.execute(f"SELECT COUNT(*) {base}", [fq] + args).fetchone()[0]
            rows = con.execute(
                f"SELECT {cols}, snippet(fts, 2, '[[', ']]', ' … ', 14) AS snip {base} ORDER BY {order} LIMIT ? OFFSET ?",
                [fq] + args + [limit, offset],
            ).fetchall()
    else:
        sql_where = " AND ".join(where)
        total = con.execute(f"SELECT COUNT(*) FROM files f WHERE {sql_where}", args).fetchone()[0]
        rows = con.execute(
            f"SELECT {cols}, '' AS snip FROM files f WHERE {sql_where} ORDER BY {order} LIMIT ? OFFSET ?",
            args + [limit, offset],
        ).fetchall()
    return total, [dict(r) for r in rows]


def upsert_file(con, path, size, mtime, title, body, truncated):
    now = time.time()
    con.execute(
        "INSERT INTO files(path,size,mtime,title,missing,truncated,indexed_at) VALUES(?,?,?,?,0,?,?) "
        "ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, title=excluded.title, "
        "missing=0, truncated=excluded.truncated, indexed_at=excluded.indexed_at",
        (path, size, mtime, title, truncated, now),
    )
    fid = con.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()[0]
    con.execute("DELETE FROM fts WHERE rowid=?", (fid,))
    con.execute("INSERT INTO fts(rowid,path,title,body) VALUES(?,?,?,?)", (fid, path, title, body))
    return fid


def mark_missing(con, fid):
    con.execute("UPDATE files SET missing=1 WHERE id=?", (fid,))
    con.execute("DELETE FROM fts WHERE rowid=?", (fid,))


def title_of(path, body):
    for line in body.splitlines()[:60]:
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()[:200]
        if s.startswith("title:"):
            return s[6:].strip().strip("'\"")[:200]
    return os.path.basename(path)


def read_text(path, max_bytes):
    with open(path, "rb") as f:
        raw = f.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    return raw[:max_bytes].decode("utf-8", errors="replace"), truncated


def index_one(con, path, max_bytes):
    """Re-read one file into the index (used after edits). Returns False if gone."""
    try:
        st = os.stat(path)
    except OSError:
        row = con.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
        if row:
            mark_missing(con, row[0])
            con.commit()
        return False
    body, trunc = read_text(path, max_bytes)
    upsert_file(con, path, st.st_size, st.st_mtime, title_of(path, body), body, 1 if trunc else 0)
    con.commit()
    return True
