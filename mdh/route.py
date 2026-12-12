"""Which model answers a message, and in what order to fall back. Pure functions: the chat passes in
the usage snapshot (usage.snapshot / usage.preferred_order) and a classifier callable."""
import re

from . import db

PROVIDERS = ("claude", "codex")

DEFAULT_RULES = db.DEFAULT_CONFIG["chat_routing_rules"]


def other(p):
    return "codex" if p == "claude" else "claude"


def available(snap):
    return [p for p in PROVIDERS if (snap.get(p) or {}).get("available")]


def why_unavailable(snap, p):
    s = snap.get(p) or {}
    return ", ".join(s.get("reasons") or []) or "no usage data"


def classifier_prompt(rules, last, recent, message):
    """recent: [(user, provider, reply)] oldest first, already short."""
    ctx = "\n".join(f"- user: {u}\n  {p} answered: {r}" for u, p, r in recent) or "(none: this is the first message)"
    return (
        "You route a user's message in a coding chat to one of two assistants: claude or codex.\n"
        f"Routing rules:\n{rules.strip()}\n\n"
        f"Last answer came from: {last or 'nobody yet'}\n"
        f"Recent turns:\n{ctx}\n\n"
        f"New message:\n<<<\n{message[:2000]}\n>>>\n\n"
        "Reply with exactly one word: claude, codex, or either (either = both suit it equally)."
    )


def parse_verdict(text):
    words = re.findall(r"[a-z]+", (text or "").lower())
    for w in words[:5]:
        if w in ("claude", "codex", "either"):
            return w
    return None


def decide(snap, order, forced=None, last=None, classify=None):
    """Returns (provider, reason).

    snap: usage.snapshot(); order: usage.preferred_order() (available first, most headroom first);
    forced: provider from /claude or /codex; classify(): 'claude' | 'codex' | 'either' | None (failed)."""
    avail = available(snap)
    if forced:
        if forced in avail or not avail:
            return forced, f"forced with /{forced}"
        return other(forced), f"/{forced} is forced but {forced} is unavailable ({why_unavailable(snap, forced)})"
    if len(avail) == 1:
        p = avail[0]
        return p, f"only {p} is available ({other(p)}: {why_unavailable(snap, other(p))})"
    if not avail:
        return order[0], "neither subscription shows as available; trying the one with most headroom"
    verdict = None
    err = ""
    if classify is not None:
        try:
            verdict = classify()
        except Exception as e:  # the classifier must never stop the chat
            err = str(e)[:120]
    if verdict in PROVIDERS:
        return verdict, "classifier: " + ("follow-up / suits " + verdict if verdict == last else "suits " + verdict)
    if verdict == "either":
        return order[0], "classifier: either suits; most forecast headroom"
    return order[0], "classifier failed" + (f" ({err})" if err else "") + "; most forecast headroom"


def fallback_order(first):
    return [first, other(first)]
