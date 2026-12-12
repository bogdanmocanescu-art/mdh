"""mdh: one terminal chat over your own Claude and ChatGPT (Codex) subscription logins.

Each message goes to the model that suits it (a quick Haiku classifier call, rules in config.json),
falls back to the other one when a subscription runs out or a call fails, and each model is told what
the other said and changed since its last turn.
"""
import argparse
import os
import subprocess
import sys
import threading
import time
import uuid

from rich.console import Console
from rich.table import Table

from . import changes, chatstore, commands, db, engines, guard, handoff, route, usage
from .engines import Cancelled, TurnError

HISTORY = os.path.join(db.DATA, "chat_history")
RUN_DIR = os.path.join(db.DATA, "run")
NAME = "MDH (Model Dual Harness)"


class Chat:
    def __init__(self, state, exchanges, cfg, console, out=None):
        self.state = state
        self.exchanges = exchanges
        self.cfg = cfg
        self.con = console
        self.out = out or sys.stdout
        self.last_after = chatstore.load_snapshot(state["id"])
        self.cache = {}           # dir mode: earlier copies of files seen changing
        self.learned_model = {"claude": "", "codex": ""}

    # ---- small output helpers ----------------------------------------------
    def dim(self, text):
        self.con.print(text, style="dim", markup=False, highlight=False)

    def warn(self, text):
        self.con.print(text, style="yellow", markup=False, highlight=False)

    @property
    def cwd(self):
        return self.state["cwd"]

    def save(self):
        chatstore.save_state(self.state)

    def model_label(self, p):
        m = self.state["models"].get(p) or self.learned_model.get(p)
        if not m and p == "codex":
            m = engines.codex_default_model()
        return m or "default"

    # ---- routing --------------------------------------------------------------
    def route(self, message):
        snap = usage.snapshot()
        order, _ = usage.preferred_order(list(route.PROVIDERS))
        last = self.state.get("last_provider")

        def classify():
            recent = [(e.get("user", "")[:300], e.get("provider") or "?", (e.get("text") or "")[:300])
                      for e in self.exchanges[-3:]]
            prompt = route.classifier_prompt(self.cfg.get("chat_routing_rules") or route.DEFAULT_RULES, last,
                                             recent, message)
            text, _secs = engines.classify(self.cfg, prompt)
            return route.parse_verdict(text)
        return route.decide(snap, order, self.state.get("forced"), last, classify)

    # ---- one provider attempt -------------------------------------------------
    def prompt_for(self, p, message, note, external):
        since = self.state["seen"].get(p, 0)
        seed = self.state["seed"] if self.state["seed_pending"].get(p) else None
        ext = handoff.external_since(self.exchanges, since, external)
        return handoff.catchup(self.exchanges, since, ext, seed) + note + message

    def attempt(self, p, message, note, external, turn):
        """Run message on provider p. Retries once with a fresh session if the saved one can't be resumed."""
        for fresh in (False, True):
            full = self.prompt_for(p, message, note, external)
            cmd = self.command(p)
            turn["header_done"] = False
            try:
                parser = engines.run(p, cmd, full, self.cwd, turn["guard_log"],
                                     lambda ev: self.on_event(p, ev, turn))
            except TurnError as e:
                self.end_line(turn)
                self.note_session(p, e.session)
                if e.resume_failed and not fresh:
                    self.dim(f"· {p}'s saved session could not be resumed ({str(e)[:120]}); "
                             f"starting a new one and sending it the chat transcript instead")
                    self.reset_session(p)
                    self.state["seen"][p] = 0
                    continue
                raise
            self.end_line(turn)
            self.note_session(p, parser.session)
            return parser
        raise TurnError("could not start a session")

    def command(self, p):
        st, mode = self.state, self.state["mode"]
        if p == "claude":
            s = st["sessions"]["claude"]
            return engines.claude_cmd(self.cfg, s["id"], s["started"], mode, st["models"]["claude"],
                                      st["efforts"]["claude"], bool(self.cfg.get("chat_claude_mcp")))
        return engines.codex_cmd(self.cfg, st["sessions"]["codex"]["id"], mode, self.cwd,
                                 st["models"]["codex"], st["efforts"]["codex"])

    def note_session(self, p, sid):
        if p == "claude":
            # claude keeps a session once it has started one under our id
            if sid:
                self.state["sessions"]["claude"]["started"] = True
        elif sid:
            self.state["sessions"]["codex"]["id"] = sid

    def reset_session(self, p):
        if p == "claude":
            self.state["sessions"]["claude"] = {"id": str(uuid.uuid4()), "started": False}
        else:
            self.state["sessions"]["codex"] = {"id": None}

    # ---- streaming output -----------------------------------------------------
    def header(self, p, turn):
        if not turn["header_done"]:
            turn["header_done"] = True
            self.con.rule(f"{p} · {self.model_label(p)} · {self.state['mode']} · {turn['reason']}",
                          style="dim", align="left")

    def on_event(self, p, ev, turn):
        kind = ev[0]
        if kind == "model":
            self.learned_model[p] = ev[1] or self.learned_model[p]
            if p == "claude":
                self.header(p, turn)
            return
        if kind == "session":
            if p == "codex":
                self.header(p, turn)
            return
        if kind == "hook" and str(ev[1]).startswith("PreToolUse"):
            return
        self.header(p, turn)
        if kind == "text":
            self.out.write(ev[1])
            self.out.flush()
            turn["at_bol"] = ev[1].endswith("\n")
            turn["wrote"] = True
        elif kind == "tool":
            self.end_line(turn)
            name, inp = ev[1], ev[2]
            from .events import summarize
            self.dim("· " + summarize(name, inp))
            turn["tools"].append({"provider": p, "tool": name, "summary": summarize(name, inp)})
            self._tool_hint(name, inp, turn)
        elif kind == "guard":
            e = ev[1]
            turn["checks"].append(e)
            if not e.get("allowed"):
                self.end_line(turn)
                self.warn(f"✗ signafAIde blocked {e.get('summary')}: {e.get('reason')}")
        elif kind == "hook":
            self.end_line(turn)
            self.dim(f"· hook ran: {ev[1]} (not mdh's own)")
        elif kind == "warning":
            self.end_line(turn)
            self.dim(f"· {p}: {ev[1][:300]}")

    def _tool_hint(self, name, inp, turn):
        inp = inp if isinstance(inp, dict) else {}
        if name in ("Bash", "shell", "exec_command"):
            turn["commands"].append(str(inp.get("command") or ""))
        elif name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
            fp = inp.get("file_path") or inp.get("notebook_path")
            if fp:
                edits = turn["tool_edits"].setdefault(os.path.abspath(os.path.join(self.cwd, fp)), [])
                if name == "Edit":
                    edits.append((inp.get("old_string") or "", inp.get("new_string") or ""))
                elif name == "MultiEdit":
                    for e in inp.get("edits") or []:
                        edits.append((e.get("old_string") or "", e.get("new_string") or ""))
        elif name == "file_change":
            for c in inp.get("changes") or []:
                if c.get("path"):
                    turn["tool_edits"].setdefault(os.path.abspath(os.path.join(self.cwd, c["path"])), [])

    def end_line(self, turn):
        if turn.get("wrote") and not turn.get("at_bol"):
            self.out.write("\n")
            self.out.flush()
            turn["at_bol"] = True

    # ---- a whole turn, with fallback ---------------------------------------------
    def new_turn(self, reason):
        os.makedirs(RUN_DIR, exist_ok=True)
        log = os.path.join(RUN_DIR, f"guard-{self.state['id']}.jsonl")
        return {"reason": reason, "guard_log": log, "tools": [], "checks": [], "commands": [], "tool_edits": {},
                "wrote": False, "at_bol": True, "header_done": False}

    def run_turn(self, message, first=None, reason="", save=True, kind="chat"):
        """Returns the answer text ('' on failure)."""
        before = changes.snapshot(self.cwd) if save else None
        external = [p for p, _ in changes.changed_paths(self.last_after, before)] if save and self.last_after else []
        if first is None:
            first, reason = self.route(message)
        turn = self.new_turn(reason)
        tried, note, used, parser, outcome, error = [], "", None, None, "error", ""
        for i, p in enumerate(route.fallback_order(first)):
            if i > 0:
                turn["reason"] = f"fallback after {tried[-1]['provider']} failed"
            try:
                parser = self.attempt(p, message, note, external, turn)
                usage.record_call(p, True)
                tried.append({"provider": p, "ok": True})
                used, outcome = p, "ok"
                break
            except Cancelled:
                self.end_line(turn)
                self.dim(f"· stopped; {p}'s process group was killed")
                tried.append({"provider": p, "ok": False, "error": "cancelled"})
                used, outcome, error = p, "cancelled", "stopped by the user"
                break
            except (TurnError, OSError) as e:
                err = str(e) or type(e).__name__
                usage.record_call(p, False, err)
                tried.append({"provider": p, "ok": False, "error": err[:300]})
                error = err
                if i == 0:
                    other = route.other(p)
                    self.dim(f"· {p} failed ({err[:160]}); retrying on {other}")
                    partial = changes.build(before, changes.snapshot(self.cwd), dict(self.cache)) if save else None
                    note = handoff.failed_attempt(p, err, partial, getattr(e, "partial_text", ""))
                else:
                    self.warn(f"both providers failed. {p}: {err[:300]}")
        text = parser.text if parser else ""
        if not save:
            self.save()
            return text if outcome == "ok" else ""
        after = changes.snapshot(self.cwd)
        ch = changes.build(before, after, self.cache)
        self.drop_blocked(turn)
        self.merge_tool_edits(ch, turn, after)
        answered_by = used or (tried[-1]["provider"] if tried else first)
        ex = {"n": len(self.exchanges) + 1, "ts": time.time(), "kind": kind, "user": message,
              "provider": answered_by, "providers_tried": [t["provider"] for t in tried], "outcome": outcome,
              "text": text if outcome == "ok" else (text + f"\n({outcome}: {error[:300]})").strip(),
              "changes": ch, "commands": turn["commands"], "external": external}
        self.exchanges.append(ex)
        chatstore.add_exchange(self.state, ex)
        if outcome == "ok":
            self.state["seen"][answered_by] = len(self.exchanges)
            self.state["seed_pending"][answered_by] = False
            self.state["last_provider"] = answered_by
        elif outcome == "cancelled":
            self.state["seen"][answered_by] = len(self.exchanges)
        try:
            os.remove(turn["guard_log"])  # per-turn scratch; the signed record is in the signafAIde store
        except OSError:
            pass
        self.last_after = after
        chatstore.save_snapshot(self.state["id"], changes.persistable(after))
        self.save()
        if ch["files"]:
            self.dim("changed: " + changes.short_list([f["path"] for f in ch["files"]])
                     + (" (folder check capped)" if ch.get("capped") else ""))
        guard.record_turn({
            "chat": self.state["id"], "turn": ex["n"], "kind": kind, "cwd": self.cwd, "mode": self.state["mode"],
            "routing": {"first": first, "reason": reason, "forced": self.state.get("forced")},
            "attempts": tried, "provider": answered_by, "model": self.model_label(answered_by),
            "tool_calls": turn["tools"],
            "checks": [{k: c.get(k) for k in ("provider", "tool", "summary", "allowed", "reason")} for c in turn["checks"]],
            "changed_files": [f["path"] for f in ch["files"]], "outcome": outcome, "error": error[:300],
            "answer_chars": len(text),
        })
        return text if outcome == "ok" else ""

    @staticmethod
    def drop_blocked(turn):
        """Commands signafAIde blocked did not run: keep a note, never their arguments (they may hold the
        secret that got them blocked), so the other model is not handed it in a catch-up."""
        blocked = [c for c in turn["checks"] if not c.get("allowed")]
        if not blocked:
            return
        from .events import summarize
        kept = []
        for cmd in turn["commands"]:
            flat = " ".join(cmd.split())
            hit = next((b for b in blocked if b.get("summary") == summarize("Bash", {"command": cmd})
                        or b.get("summary", "").partition(": ")[2].rstrip("…") in flat), None)
            kept.append(f"[a {hit.get('tool')} call blocked by signafAIde before it ran]" if hit else cmd)
        turn["commands"] = kept
        for t in turn["tools"]:
            if any(t["summary"] == b.get("summary") for b in blocked):
                t["summary"] = f"{t['tool']}: [blocked by signafAIde before it ran]"
        for b in blocked:
            b["summary"] = f"{b.get('tool')}: [arguments not kept]"

    def merge_tool_edits(self, ch, turn, after):
        """Files the tools say they edited: add those the folder check missed (outside it, or capped), and use
        the edit itself as the diff when no earlier copy of the file was kept."""
        root = after["root"]
        by_path = {f["path"]: f for f in ch["files"]}
        for absp, edits in turn["tool_edits"].items():
            rel = os.path.relpath(absp, root)
            if rel.startswith(".."):
                rel = absp
            f = by_path.get(rel)
            tool_diff = "".join(changes.unified(rel, o, n, changes.PER_FILE // max(1, len(edits)))
                                for o, n in edits)[:changes.PER_FILE]
            if f is None:
                ch["files"].append({"path": rel, "how": "edited (seen in tool calls)",
                                    "diff": tool_diff or "(not in the folder check; read the file)\n"})
            elif f["diff"].startswith("(no earlier copy") and tool_diff:
                f["diff"] = tool_diff

    # ---- commands --------------------------------------------------------------
    def handle(self, line):
        """Returns False to exit."""
        name, args = commands.parse(line)
        if name is None:
            self.run_turn(args[0])
            return True
        if name == "pass":
            p = self.state.get("forced") or self.state.get("last_provider")
            if p:
                self.run_turn(args[0], first=p, reason=f"/command passed through to {p}")
            else:
                self.run_turn(args[0])
            return True
        fn = getattr(self, "cmd_" + name)
        r = fn(args)
        return r is not False

    def cmd_help(self, args):
        self.con.print(commands.help_text(), markup=False, highlight=False)

    def cmd_exit(self, args):
        return False

    def cmd_claude(self, args):
        self.state["forced"] = "claude"
        self.save()
        self.dim("· every message goes to Claude until /auto")

    def cmd_codex(self, args):
        self.state["forced"] = "codex"
        self.save()
        self.dim("· every message goes to Codex until /auto")

    def cmd_auto(self, args):
        self.state["forced"] = None
        self.save()
        self.dim("· routing each message again")

    def cmd_mode(self, args):
        m, err = commands.parse_mode(args)
        if err:
            self.warn(err)
        elif m:
            self.state["mode"] = m
            self.save()
        self.dim(f"· mode: {self.state['mode']}  (read = no edits, edit = edits in the folder, full = no checks "
                 f"or sandbox; signafAIde still checks every tool call)")

    def cmd_model(self, args):
        p, m, err = commands.parse_model(args, engines.vendor_of)
        if err:
            self.warn(err)
            return
        if p and m:
            self.state["models"][p] = "" if m == "default" else m
            self.save()
        slugs, _ = engines.codex_models()
        self.dim(f"· claude: {self.model_label('claude')}   choices: {', '.join(engines.CLAUDE_MODELS)}, "
                 f"a full claude-* id, or default")
        self.dim(f"· codex:  {self.model_label('codex')}   choices: {', '.join(slugs) or 'see codex'}, or default")

    def cmd_effort(self, args):
        _slugs, eff = engines.codex_models()
        levels = eff.get(self.model_label("codex")) or list(engines.CODEX_EFFORTS_DEFAULT)
        provs, level, err = commands.parse_effort(args, levels)
        if err:
            self.warn(err)
            return
        if level is not None:
            for p in provs:
                self.state["efforts"][p] = level
            self.save()
        self.dim(f"· effort  claude: {self.state['efforts']['claude'] or 'default'} "
                 f"({', '.join(engines.CLAUDE_EFFORTS)})   codex: {self.state['efforts']['codex'] or 'default'} "
                 f"({', '.join(levels)})")

    def cmd_clear(self, args):
        old = self.state
        self.state = chatstore.new_state(self.cwd, old["mode"])
        for k in ("models", "efforts", "forced"):
            self.state[k] = old[k]
        self.exchanges, self.cache = [], {}
        self.last_after = None
        self.save()
        self.dim(f"· new chat {self.state['id']}")

    def cmd_compact(self, args):
        if not self.exchanges:
            self.dim("· nothing to compact yet")
            return
        p = self.state.get("forced") or self.state.get("last_provider") or "claude"
        prompt = ("Summarise this conversation for a fresh session that has seen none of it: the goal, decisions, "
                  "files changed and why, what is done, what is still open, and anything the user asked to keep in "
                  "mind. Plain text, at most 400 words. Do not use tools.")
        summary = self.run_turn(prompt, first=p, reason="/compact summary", save=False)
        if not summary:
            self.warn("compact failed; the chat is unchanged")
            return
        for q in route.PROVIDERS:
            self.reset_session(q)
            self.state["seen"][q] = len(self.exchanges)
            self.state["seed_pending"][q] = True
        self.state["seed"] = summary
        self.save()
        self.dim("· fresh sessions for both; each gets this summary with its next message")

    def cmd_status(self, args):
        st = self.state
        snap = usage.snapshot()
        rows = [("folder", self.cwd), ("chat", st["id"]), ("mode", st["mode"]),
                ("routing", f"forced: {st['forced']}" if st["forced"] else "auto"),
                ("last answer", st.get("last_provider") or "-"),
                ("claude", f"model {self.model_label('claude')}, effort {st['efforts']['claude'] or 'default'}, "
                           f"session {st['sessions']['claude']['id']}"
                           + ("" if st["sessions"]["claude"]["started"] else " (not started)")),
                ("codex", f"model {self.model_label('codex')}, effort {st['efforts']['codex'] or 'default'}, "
                          f"thread {st['sessions']['codex']['id'] or '(not started)'}"),
                ("turns", str(len(self.exchanges)))]
        for p in route.PROVIDERS:
            s = snap.get(p) or {}
            rows.append((f"{p} usage", ("available" if s.get("available") else "unavailable: "
                                        + ", ".join(s.get("reasons") or [])) +
                         f", highest window {s.get('highest_used', 0):.0f}%"))
        for k, v in rows:
            self.con.print(f"  {k:<12} {v}", markup=False, highlight=False)

    def cmd_usage(self, args):
        self.con.print(usage_table(usage.snapshot()))

    def cmd_resume(self, args):
        cid = args[0] if args else pick(self.con)
        if not cid:
            return
        state, exs = chatstore.load(cid)
        if not state:
            self.warn(f"no chat {cid}")
            return
        self.switch(state, exs)

    def switch(self, state, exs):
        self.state, self.exchanges = state, exs
        self.last_after = chatstore.load_snapshot(state["id"])
        self.cache = {}
        if os.path.isdir(state["cwd"]) and os.path.realpath(state["cwd"]) != os.path.realpath(os.getcwd()):
            os.chdir(state["cwd"])
            self.dim(f"· working in {state['cwd']} (the chat's folder)")
        self.dim(f"· resumed {state['id']}: {len(exs)} turns; claude session "
                 f"{state['sessions']['claude']['id'] if state['sessions']['claude']['started'] else '(none yet)'}, "
                 f"codex thread {state['sessions']['codex']['id'] or '(none yet)'}")

    def cmd_init(self, args):
        agents = os.path.join(self.cwd, "AGENTS.md")
        claude_md = os.path.join(self.cwd, "CLAUDE.md")
        if os.path.exists(agents):
            self.dim("· AGENTS.md exists: it will be updated in place, not replaced")
            ask = ("AGENTS.md already exists in this folder. Update it in place for coding agents: keep what is still "
                   "right, fix what is out of date, add what is missing (project overview, layout, how to build, "
                   "run and test, conventions). Then say briefly what you changed.")
        else:
            ask = ("Write AGENTS.md in this folder: instructions for coding agents working here. Look at the folder "
                   "first. Cover: what the project is, its layout, how to build, run and test it, and its "
                   "conventions. Keep it short and specific to this folder. Write only AGENTS.md.")
        first = self.state.get("forced")
        reason = "/init"
        if not first:
            first, reason = self.route(ask)
        self.run_turn(ask, first=first, reason=reason, kind="init")
        if not os.path.exists(agents):
            self.warn("AGENTS.md was not written; CLAUDE.md left as it is")
            return
        if not os.path.exists(claude_md):
            with open(claude_md, "w") as f:
                f.write("@AGENTS.md\n")
            self.dim("· wrote CLAUDE.md with the line @AGENTS.md, so Claude reads the same instructions")
        else:
            with open(claude_md) as f:
                has = "@AGENTS.md" in f.read()
            self.dim("· CLAUDE.md already imports AGENTS.md" if has else
                     "· CLAUDE.md exists and was not changed; add the line @AGENTS.md to it so Claude reads AGENTS.md")

    def cmd_review(self, args):
        if not changes.git_root(self.cwd):
            self.warn("not a git repository: nothing to review")
            return
        ask = ("Review the uncommitted changes in this git repository: run `git status` and `git diff HEAD`, and "
               "read untracked files. Report bugs, risks and missing tests, most important first, each with the "
               "file and line and a concrete fix. Do not edit any file." + (" Focus: " + " ".join(args) if args else ""))
        snap = usage.snapshot()
        first = self.state.get("forced") or ("claude" if (snap.get("claude") or {}).get("available") else "codex")
        self.run_turn(ask, first=first, reason="/review", kind="review")

    def cmd_diff(self, args):
        if not changes.git_root(self.cwd):
            self.warn("not a git repository")
            return
        stat = subprocess.run(["git", "diff", "HEAD", "--stat"], cwd=self.cwd, capture_output=True, text=True).stdout
        untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=self.cwd,
                                   capture_output=True, text=True).stdout.split()
        body = subprocess.run(["git", "-c", "color.ui=always", "diff", "HEAD"], cwd=self.cwd, capture_output=True,
                              text=True).stdout
        text = (stat or "no changes to tracked files\n") + \
            ("untracked: " + ", ".join(untracked[:30]) + "\n" if untracked else "") + "\n" + body
        if sys.stdout.isatty():
            subprocess.run(["less", "-R", "-F", "-X"], input=text, text=True)
        else:
            self.out.write(text)

    def cmd_mcp(self, args):
        from .providers import _env
        for label, cmd in (("claude", [self.cfg.get("claude_bin", "claude"), "mcp", "list"]),
                           ("codex", [self.cfg.get("codex_bin", "codex"), "mcp", "list"])):
            self.con.rule(label, style="dim", align="left")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, env=_env(), cwd=self.cwd)
                self.con.print((r.stdout or r.stderr).strip() or "(none)", markup=False, highlight=False)
            except (OSError, subprocess.TimeoutExpired) as e:
                self.warn(f"{label} mcp list failed: {e}")
        if not self.cfg.get("chat_claude_mcp"):
            self.dim("· mdh runs claude with --strict-mcp-config, so these Claude servers are not loaded in the chat "
                     "(set chat_claude_mcp to true in config.json to load them). Codex loads its own.")

    def cmd_verify(self, args):
        ok, text = guard.verify()
        self.con.print(text, markup=False, highlight=False)


# ---- module helpers -------------------------------------------------------------

def usage_table(snap):
    t = Table(box=None, pad_edge=False, show_header=True, header_style="dim")
    for c in ("provider", "state", "window", "used", "at reset", "resets"):
        t.add_column(c)
    for p in route.PROVIDERS:
        s = snap.get(p) or {}
        state = "available" if s.get("available") else "unavailable: " + ", ".join(s.get("reasons") or [])
        wins = s.get("windows") or {}
        if not wins:
            t.add_row(p, state, "-", "-", "-", "-")
        for i, (w, f) in enumerate(sorted(wins.items())):
            reset = time.strftime("%a %H:%M", time.localtime(f["resets_at"])) if f.get("resets_at") else "-"
            proj = f"{f['projected_at_reset']:.0f}%" if f.get("projected_at_reset") is not None else "-"
            t.add_row(p if i == 0 else "", state if i == 0 else "", w, f"{f['used_percent']:.0f}%", proj, reset)
    return t


def pick(con, cwd=None):
    chats = chatstore.list_chats(cwd)
    if not chats:
        con.print("no saved chats", style="dim")
        return None
    for i, c in enumerate(chats, 1):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c["mtime"]))
        first = " ".join(c["first"].split())[:60]
        con.print(f"{i:>3}. {when}  {c['cwd']}  [{'+'.join(c['providers'])}] {c['turns']} turns  {first}",
                  markup=False, highlight=False)
    try:
        ans = input("number (Enter to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if ans.isdigit() and 1 <= int(ans) <= len(chats):
        return chats[int(ans) - 1]["id"]
    return None


def read_message(prompt):
    """One message; a line ending in a backslash continues."""
    lines = []
    cur = prompt
    while True:
        line = input(cur)
        if line.endswith("\\"):
            lines.append(line[:-1])
            cur = "… "
            continue
        lines.append(line)
        return "\n".join(lines)


def setup_readline():
    try:
        import readline
    except ImportError:
        return
    try:
        readline.read_history_file(HISTORY)
    except OSError:
        pass
    readline.set_history_length(2000)
    import atexit

    def save():
        try:
            os.makedirs(os.path.dirname(HISTORY), exist_ok=True)
            readline.write_history_file(HISTORY)
        except OSError:
            pass
    atexit.register(save)


def parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="mdh", description=f"{NAME}: one terminal chat over your own Claude and ChatGPT (Codex) "
                                f"subscriptions. Each message goes to the model that suits it, with fallback.")
    ap.add_argument("command", nargs="?", choices=["verify"], help="verify: check the signafAIde records")
    ap.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the last chat in this folder")
    ap.add_argument("--resume", nargs="?", const="", default=None, metavar="ID",
                    help="resume a saved chat (no id: pick from a list)")
    ap.add_argument("--dangerously-skip-permissions", dest="skip", action="store_true",
                    help="full mode for both: claude --dangerously-skip-permissions, codex "
                         "--dangerously-bypass-approvals-and-sandbox")
    ap.add_argument("--mode", choices=engines.MODES, help="permission mode (default: edit)")
    return ap.parse_args(argv)


def start_mode(a, cfg):
    if a.skip:
        return "full"
    return a.mode or cfg.get("chat_default_mode") or "edit"


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    if a.command == "verify":
        ok, text = guard.verify()
        print(text)
        return 0 if ok else 1
    con = Console(highlight=False)
    cfg = db.load_config()
    if "chat_routing_rules" not in _file_keys():
        db.save_config(cfg)  # writes the editable defaults (routing rules) into config.json
    usage.init()
    threading.Thread(target=usage.poll_once, daemon=True).start()
    cwd = os.getcwd()
    state, exs = None, []
    if a.resume is not None:
        cid = a.resume or pick(con)
        if not cid:
            return 0
        state, exs = chatstore.load(cid)
        if not state:
            con.print(f"no chat {cid}", style="yellow")
            return 1
    elif a.cont:
        cid = chatstore.last_for(cwd)
        if cid:
            state, exs = chatstore.load(cid)
        else:
            con.print("no earlier chat in this folder; starting a new one", style="dim")
    mode = start_mode(a, cfg)
    if state is None:
        state = chatstore.new_state(cwd, mode)
    else:
        state["mode"] = mode  # like Claude Code: bypass is opt-in on every start, also when resuming
    chat = Chat(state, exs, cfg, con)
    if exs:
        chat.switch(state, exs)
    chat.save()
    con.print(f"[bold]{NAME}[/bold]  [dim]{chat.cwd} · mode {chat.state['mode']} · /help[/dim]")
    setup_readline()
    while True:
        st = chat.state
        tag = st["mode"] + (f" · {st['forced']}" if st.get("forced") else "")
        try:
            line = read_message(f"\001\033[2m\002{tag}\001\033[0m\002 › " if sys.stdin.isatty() else f"{tag} › ")
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print()
            continue
        if not line.strip():
            continue
        try:
            if chat.handle(line) is False:
                break
        except KeyboardInterrupt:
            chat.dim("· stopped")
    return 0


def _file_keys():
    import json
    try:
        with open(db.CONFIG_PATH) as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


if __name__ == "__main__":
    sys.exit(main())
