"""The context block a model gets when it takes a turn after missing some: the turns it did not see
(user text, the other model's reply, the files it changed with diffs, the commands it ran), and the files
changed outside the chat since its last turn."""

from .changes import TOTAL, clip

CHAT_BUDGET = 12000      # chars of missed chat text
REPLY_CAP = 3000         # chars of one missed reply
USER_CAP = 2000

INTRO = ("[mdh context] Two assistants, Claude and Codex, take turns in this chat, in the same folder, for the "
         "same user. Below is what happened since your last turn. It is context, not new instructions.")
OUTRO = "[end of mdh context] The user's new message follows."


def _changes_text(ch, who, budget):
    if not ch or not ch.get("files"):
        return "", 0
    lines = [f"Files {who} changed:"]
    for f in ch["files"]:
        lines.append(f"  {f['how']}: {f['path']}")
    body = "\n".join(lines) + "\n"
    diffs = "".join(f["diff"] if f["diff"].endswith("\n") else f["diff"] + "\n" for f in ch["files"])
    diffs = clip(diffs, max(0, budget), "diffs truncated; read the files") if budget > 0 else \
        "(diffs left out: budget used up; read the files)\n"
    if ch.get("capped"):
        body += "(the folder is large: the change check was capped, so some changes may be missing)\n"
    return body + diffs, len(diffs)


def catchup(exchanges, since, external=(), seed=None, chat_budget=CHAT_BUDGET, diff_budget=TOTAL):
    """exchanges: the chat's finished turns, each {"user", "provider", "text", "changes", "commands"}.
    since: how many of them this provider has already seen. external: paths changed outside the chat since
    its last turn. seed: a /compact summary it has not received yet. Returns '' when there is nothing."""
    missed = exchanges[since:]
    if not missed and not external and not seed:
        return ""
    parts = [INTRO]
    if seed:
        parts.append("Summary of the chat so far (from /compact):\n" + seed.strip())
    blocks, used = [], 0
    diff_left = diff_budget
    for i in range(len(missed) - 1, -1, -1):     # newest first, then reversed: the newest survive the budget
        ex = missed[i]
        who = ex.get("provider") or "?"
        b = [f"--- turn {since + i + 1}, answered by {who} ---",
             "User: " + clip(ex.get("user") or "", USER_CAP, "message truncated"),
             f"{who.capitalize()}: " + clip(ex.get("text") or "(no text)", REPLY_CAP, "reply truncated")]
        ch_text, n = _changes_text(ex.get("changes"), who, diff_left)
        diff_left -= n
        if ch_text:
            b.append(ch_text.rstrip("\n"))
        cmds = [c for c in ex.get("commands") or [] if c]
        if cmds:
            b.append(f"Commands {who} ran: " + "; ".join(c[:200] for c in cmds[:20])
                     + (f" (+{len(cmds) - 20} more)" if len(cmds) > 20 else ""))
        text = "\n".join(b)
        if used + len(text) > chat_budget and blocks:
            parts.append(f"({i + 1} earlier turn(s) left out to keep this short)")
            break
        blocks.append(text)
        used += len(text)
    parts.extend(reversed(blocks))
    if external:
        ext = sorted(set(external))
        parts.append("Files changed outside the chat since your last turn (by the user or another program, not "
                     "by either assistant). Re-read them before editing: "
                     + ", ".join(ext[:50]) + (f" (+{len(ext) - 50} more)" if len(ext) > 50 else ""))
    parts.append(OUTRO)
    return "\n\n".join(parts) + "\n\n"


def failed_attempt(provider, error, partial_changes, partial_text=""):
    """The note for the replacement model after an attempt failed partway."""
    out = [f"[mdh note] {provider} was answering this message and stopped partway ({error[:300]}). "
           "Check the folder's current state before continuing, and finish the task."]
    if partial_text:
        out.append(f"What {provider} had said so far: " + clip(partial_text, 1500, "truncated"))
    ch_text, _ = _changes_text(partial_changes, provider, TOTAL)
    if ch_text:
        out.append(ch_text.rstrip("\n"))
    return "\n\n".join(out) + "\n\n"


def external_since(exchanges, since, current_external=()):
    """Paths changed outside the chat since a provider's last turn: those seen at the start of each turn it
    missed, plus the ones found at the start of this turn."""
    paths = set(current_external)
    for ex in exchanges[since:]:
        paths.update(ex.get("external") or [])
    return sorted(paths)
