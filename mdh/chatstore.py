"""Chats on disk: <data>/chats/<id>.jsonl, append-only. A "meta" line holds the chat state (the last one
wins); an "exchange" line holds one finished turn. <id>.snap.json keeps the folder snapshot after the last
turn, so changes made between runs are noticed after `mdh -c` / `--resume`."""
import json
import os
import time
import uuid

from . import db

CHATS = os.path.join(db.DATA, "chats")


def new_state(cwd, mode):
    return {
        "id": time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
        "cwd": cwd, "created": time.time(), "mode": mode, "forced": None, "last_provider": None,
        "models": {"claude": "", "codex": ""}, "efforts": {"claude": "", "codex": ""},
        "sessions": {"claude": {"id": str(uuid.uuid4()), "started": False}, "codex": {"id": None}},
        "seen": {"claude": 0, "codex": 0},
        "seed": None, "seed_pending": {"claude": False, "codex": False},
    }


def path(chat_id, ext=".jsonl"):
    return os.path.join(CHATS, chat_id + ext)


def append(chat_id, obj):
    os.makedirs(CHATS, exist_ok=True)
    with open(path(chat_id), "a") as f:
        f.write(json.dumps(obj, default=str) + "\n")


def save_state(state):
    append(state["id"], {"type": "meta", "ts": time.time(), "state": state})


def add_exchange(state, ex):
    append(state["id"], {"type": "exchange", **ex})


def load(chat_id):
    """(state, exchanges) or (None, []) when the chat does not exist."""
    p = path(chat_id)
    if not os.path.exists(p):
        return None, []
    state, exchanges = None, []
    with open(p) as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") == "meta":
                state = o["state"]
            elif o.get("type") == "exchange":
                o.pop("type")
                exchanges.append(o)
    return state, exchanges


def save_snapshot(chat_id, snap):
    if snap is None:
        return
    os.makedirs(CHATS, exist_ok=True)
    tmp = path(chat_id, ".snap.json.tmp")
    with open(tmp, "w") as f:
        json.dump(snap, f)
    os.replace(tmp, path(chat_id, ".snap.json"))


def load_snapshot(chat_id):
    try:
        with open(path(chat_id, ".snap.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def summary(chat_id):
    """{id, cwd, mtime, first, providers, turns} for the picker, or None."""
    p = path(chat_id)
    try:
        mtime = os.path.getmtime(p)
    except OSError:
        return None
    cwd, first, provs, turns = "", "", [], 0
    with open(p) as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") == "meta" and not cwd:
                cwd = o["state"].get("cwd", "")
            elif o.get("type") == "exchange":
                turns += 1
                if not first:
                    first = o.get("user", "")
                for pr in o.get("providers_tried") or [o.get("provider")]:
                    if pr and pr not in provs:
                        provs.append(pr)
    return {"id": chat_id, "cwd": cwd, "mtime": mtime, "first": first, "providers": provs, "turns": turns}


def list_chats(cwd=None, limit=30):
    """Newest first; only chats with at least one turn; optionally only those of one folder."""
    if not os.path.isdir(CHATS):
        return []
    ids = [n[:-6] for n in os.listdir(CHATS) if n.endswith(".jsonl")]
    ids.sort(key=lambda i: os.path.getmtime(path(i)), reverse=True)
    out = []
    for i in ids:
        s = summary(i)
        if not s or not s["turns"] or (cwd and s["cwd"] != cwd):
            continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


def last_for(cwd):
    got = list_chats(cwd, limit=1)
    return got[0]["id"] if got else None
