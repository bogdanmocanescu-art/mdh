"""Grouped tool lines, /tools, stopping a reply from another thread, and the input queue."""
import io
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from mdh import chat as chatmod
from mdh import chatstore, engines, events, guard, render, ui
from mdh.engines import Cancelled


def new_chat(tmp_path):
    cwd = str(tmp_path / "p")
    os.makedirs(cwd, exist_ok=True)
    buf = io.StringIO()
    c = chatmod.Chat(chatstore.new_state(cwd, "edit"), [], {}, Console(file=buf, width=120), out=io.StringIO())
    return c, buf


# ---- grouping --------------------------------------------------------------------------

def test_group_text_counts_by_kind():
    g = render.ToolGroup()
    for name, s in [("Bash", "Bash: ls"), ("Bash", "Bash: pwd"), ("Read", "Read: a.py"), ("Grep", "Grep: x"),
                    ("Agent", "Agent: review"), ("TodoWrite", "TodoWrite: x")]:
        g.add(name, s)
    assert g.text() == "Ran 2 commands, read 1 file, searched 1 time, 1 agent, 1 other tool"
    assert render.group_line(g, "ctrl-o to expand").plain == \
        "⏺ Ran 2 commands, read 1 file, searched 1 time, 1 agent, 1 other tool  (ctrl-o to expand)"


def test_group_of_one_shows_the_call():
    g = render.ToolGroup()
    g.add("Bash", "Bash: pytest -q")
    assert render.group_line(g, "x").plain == "⏺ Bash pytest -q"


def test_tools_collapse_to_one_line_until_text(tmp_path):
    c, buf = new_chat(tmp_path)
    t = c.new_turn("t")
    c.on_event("claude", ("model", "m"), t)
    for i, cmd in enumerate(["ls", "git log", "cat a.py"]):
        c.on_event("claude", ("tool", "Bash", {"command": cmd}, f"b{i}"), t)
        c.on_event("claude", ("tool_done", f"b{i}", True, "line1\nline2"), t)
    c.on_event("claude", ("tool", "Read", {"file_path": "x.py"}, "r1"), t)
    c.on_event("claude", ("tool_done", "r1", True, "content"), t)
    assert "Ran 3" not in buf.getvalue()          # still open: shown on the status line only
    assert "Ran 3 commands, read 1 file" in c.act.detail
    c.on_event("claude", ("text", "All good.\n\n"), t)
    c.end_line(t)
    out = buf.getvalue()
    assert out.count("Ran 3 commands, read 1 file") == 1
    assert "git log" not in out and "⎿" not in out
    assert out.index("Ran 3 commands") < out.index("All good.")


def test_failed_call_and_edits_get_their_own_lines(tmp_path):
    c, buf = new_chat(tmp_path)
    t = c.new_turn("t")
    c.on_event("claude", ("model", "m"), t)
    c.on_event("claude", ("tool", "Bash", {"command": "pytest -q"}, "b1"), t)
    c.on_event("claude", ("tool_done", "b1", False, "3 failed\nmore"), t)
    c.on_event("claude", ("tool", "Bash", {"command": "ls"}, "b2"), t)
    c.on_event("claude", ("tool_done", "b2", True, "a"), t)
    c.on_event("claude", ("tool", "Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"}, "e1"), t)
    c.on_event("claude", ("tool_done", "e1", True, "updated a.py"), t)
    c.end_line(t)
    out = buf.getvalue()
    assert "Bash pytest -q" in out and "3 failed  (+1 lines)" in out
    assert "Ran 2 commands" in out
    assert "Edit a.py" in out and "updated a.py" in out
    assert out.index("Ran 2 commands") < out.index("Edit a.py")   # the group closes before the edit


def test_tools_command_lists_every_call(tmp_path):
    c, buf = new_chat(tmp_path)
    t = c.new_turn("t")
    c.on_event("codex", ("session", "s"), t)
    c.on_event("codex", ("tool", "Bash", {"command": "echo hi"}, "i1"), t)
    c.on_event("codex", ("tool_done", "i1", True, "hi"), t)
    c.on_event("codex", ("tool", "Bash", {"command": "sleep 9"}, "i2"), t)
    c.end_line(t)
    c.act.start("codex")   # the reply is still running
    buf.truncate(0)
    buf.seek(0)
    c.handle("/tools")
    c.act.stop()
    out = buf.getvalue()
    assert "Bash echo hi" in out and "⎿ hi" in out and "Bash sleep 9" in out and "⎿ running" in out


# ---- stopping from another thread ------------------------------------------------------

def test_stop_from_another_thread_cancels_and_keeps_session(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text("import json,time\nprint(json.dumps({'type':'thread.started','thread_id':'th-9'}),flush=True)\n"
                      "time.sleep(30)\n")
    stop = engines.Stop()
    threading.Timer(0.5, stop.trigger).start()
    t0 = time.time()
    with pytest.raises(Cancelled) as e:
        engines.run("codex", [sys.executable, str(script)], "", str(tmp_path), str(tmp_path / "g"),
                    lambda ev: None, stop=stop)
    assert e.value.session == "th-9" and time.time() - t0 < 10


def test_stop_before_start_runs_nothing(tmp_path):
    stop = engines.Stop()
    stop.trigger()
    marker = tmp_path / "ran"
    with pytest.raises(Cancelled):
        engines.run("codex", [sys.executable, "-c", f"open({str(marker)!r}, 'w')"], "", str(tmp_path),
                    str(tmp_path / "g"), lambda ev: None, stop=stop)
    assert not marker.exists()


def test_classifier_call_stops_at_once(tmp_path):
    script = tmp_path / "slow"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    script.chmod(0o755)
    stop = engines.Stop()
    threading.Timer(0.5, stop.trigger).start()
    t0 = time.time()
    with pytest.raises(Cancelled):
        engines.classify({"claude_bin": str(script)}, "route this", stop=stop)
    assert time.time() - t0 < 10


def test_chat_cancel_marks_turn_cancelled(tmp_path, monkeypatch):
    c, _ = new_chat(tmp_path)
    monkeypatch.setattr(chatmod.usage, "record_call", lambda *a, **k: None)
    monkeypatch.setattr(chatmod.guard, "record_turn", lambda x: None)

    calls = []

    def run(provider, *a, stop=None, **k):
        calls.append(provider)
        c.cancel()   # the user pressed Esc while it ran
        raise Cancelled(None, "Half an answer")
    monkeypatch.setattr(engines, "run", run)
    c.run_turn("go", first="claude", reason="t")
    ex = c.exchanges[-1]
    assert ex["outcome"] == "cancelled"
    assert calls == ["claude"] and ex["providers_tried"] == ["claude"]   # a stop never falls back
    assert ex["text"].startswith("Half an answer")                        # what was shown is kept


def test_stop_during_routing_still_stops_the_turn(tmp_path, monkeypatch):
    # /init routes first, then runs the turn: an Esc pressed in between must not be forgotten
    c, _ = new_chat(tmp_path)
    monkeypatch.setattr(chatmod.usage, "record_call", lambda *a, **k: None)
    monkeypatch.setattr(chatmod.guard, "record_turn", lambda x: None)
    seen = []

    def run(provider, *a, stop=None, **k):
        seen.append(stop.is_set())
        raise Cancelled()
    monkeypatch.setattr(engines, "run", run)
    c.cancel()
    c.run_turn("go", first="claude", reason="t")
    assert seen == [True] and c.exchanges[-1]["outcome"] == "cancelled"


def test_new_command_clears_an_old_stop():
    fc = FakeChat()
    fc.stop.trigger()
    u = ui.Ui(fc)
    u.submit("/model codex")
    u.wait_worker()
    assert not fc.stop.is_set()


def test_single_failed_call_printed_once(tmp_path):
    c, buf = new_chat(tmp_path)
    t = c.new_turn("t")
    c.on_event("claude", ("model", "m"), t)
    c.on_event("claude", ("tool", "Bash", {"command": "pytest -q"}, "b1"), t)
    c.on_event("claude", ("tool_done", "b1", False, "3 failed"), t)
    c.end_line(t)
    assert buf.getvalue().count("Bash pytest -q") == 1


def test_codex_edits_and_searches_get_a_result():
    p = events.CodexParser()
    out = []
    for ev in [{"type": "item.started", "item": {"id": "i1", "type": "web_search", "query": "x"}},
               {"type": "item.completed", "item": {"id": "i1", "type": "web_search", "query": "x"}},
               {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "status": "completed",
                                                   "changes": [{"path": "a.py", "kind": "update"}]}}]:
        out += events.parse_line(p, json.dumps(ev) + "\n")
    done = {e[1]: e[2] for e in out if e[0] == "tool_done"}
    assert done == {"i1": True, "i2": True}


def test_tools_after_a_stop_says_no_result(tmp_path):
    c, buf = new_chat(tmp_path)
    t = c.new_turn("t")
    c.on_event("codex", ("session", "s"), t)
    c.on_event("codex", ("tool", "Bash", {"command": "sleep 9"}, "i2"), t)
    c.end_line(t)
    buf.truncate(0)
    buf.seek(0)
    c.handle("/tools")
    assert "no result (stopped)" in buf.getvalue()


def test_store_switch_is_one_thread_at_a_time(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(guard, "STORE", str(store))
    here = os.getcwd()
    bad = []

    def work():
        for _ in range(50):
            with guard._in_store():
                time.sleep(0.0005)
                if os.getcwd() != str(store):
                    bad.append(os.getcwd())
    ts = [threading.Thread(target=work) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not bad and os.getcwd() == here


# ---- the input queue -------------------------------------------------------------------

class FakeChat:
    def __init__(self):
        self.state = {"mode": "edit"}
        self.handled = []
        self.release = threading.Event()
        self.cancelled = False
        self.con = Console(file=io.StringIO())
        self.act = render.Activity(self.con, use_live=False)
        self.expand_hint = ""
        self.stop = engines.Stop()
        self.warned = []
        self.broken = False

    def handle(self, line):
        self.handled.append(line)
        if line == "/usage" and self.broken:
            raise RuntimeError("database is locked")
        if not line.startswith("/"):
            self.release.wait(5)
        return line != "/exit-now"

    def cancel(self):
        self.cancelled = True
        self.release.set()

    def dim(self, text):
        pass

    def warn(self, text):
        self.warned.append(text)


class Buf:
    def __init__(self, text=""):
        self.text, self.cursor_position = text, len(text)


def test_queue_while_busy_and_instant_commands():
    fc = FakeChat()
    u = ui.Ui(fc, is_exit_word=chatmod.is_exit_word)
    u.submit("first")
    assert u.busy
    u.submit("second")
    u.submit("/model codex x")
    u.submit("/status")                       # answers at once
    assert u.queue == ["second", "/model codex x"]
    assert "/status" in fc.handled
    fc.release.set()
    u.wait_worker()
    assert not u.busy
    assert u.dispatch(u.queue.pop(0)) is None
    u.wait_worker()
    assert fc.handled[-1] == "second"


def test_stop_brings_queue_back_into_the_input():
    fc = FakeChat()
    u = ui.Ui(fc)
    u.submit("long job")
    u.submit("next one")
    u.submit("and this")
    b = Buf("half typed")
    u.session = SimpleNamespace(default_buffer=b, app=None)
    u.stop_reply()
    assert fc.cancelled and u.queue == []
    assert b.text == "next one\nand this\nhalf typed" and b.cursor_position == len(b.text)
    u.wait_worker()


def test_exit_word_leaves_even_while_busy():
    fc = FakeChat()
    u = ui.Ui(fc, is_exit_word=chatmod.is_exit_word)
    u.submit("job")
    assert u.submit("exit") is ui.EXIT
    fc.release.set()
    u.wait_worker()


def test_status_line_shows_queue_and_activity():
    fc = FakeChat()
    u = ui.Ui(fc)
    fc.act.start("claude", "Ran 2 commands · now Bash: ls")
    u.busy = True
    u.queue = ["check the logs"]
    text = "".join(t for _s, t in u.message())
    assert "↳ queued: check the logs" in text
    assert "claude" in text and "Ran 2 commands" in text and "esc to stop" in text
    assert text.endswith("edit › ")


def test_old_history_is_imported_once(tmp_path):
    from prompt_toolkit.history import FileHistory
    old, new = tmp_path / "h", tmp_path / "h.ptk"
    old.write_text("first message\nsecond\n")
    ui.import_history(str(old), str(new))
    assert list(FileHistory(str(new)).load_history_strings()) == ["second", "first message"]
    old.write_text("changed\n")
    ui.import_history(str(old), str(new))
    assert "changed" not in new.read_text()


def test_instant_command_error_does_not_end_mdh():
    fc = FakeChat()
    fc.broken = True
    u = ui.Ui(fc)
    u.submit("job")
    assert u.submit("/usage") is None
    assert fc.warned and "database is locked" in fc.warned[0]
    fc.release.set()
    u.wait_worker()


def test_new_line_waits_behind_older_queued_lines():
    fc = FakeChat()
    u = ui.Ui(fc)
    u.queue = ["older"]          # the reply has just ended; the loop has not started "older" yet
    u.submit("newer")
    assert u.queue == ["older", "newer"] and fc.handled == []


def test_leaving_on_an_error_stops_the_running_reply():
    fc = FakeChat()
    u = ui.Ui(fc)
    u.submit("job")
    assert u.busy

    def boom():
        raise RuntimeError("unexpected")
    u.step = boom
    with pytest.raises(RuntimeError):
        u.loop()
    assert fc.cancelled
    u.wait_worker()
    assert not u.busy
