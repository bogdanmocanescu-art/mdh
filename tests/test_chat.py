"""The chat loop with the CLIs replaced by fakes: fallback order, catch-up of missed turns and of the other
model's edits, resume of both native sessions, and the start mode."""
import io
import os

import pytest
from rich.console import Console

from mdh import chat as chatmod
from mdh import chatstore, engines, route, usage
from mdh.engines import TurnError


class FakeParser:
    def __init__(self, text, session):
        self.text, self.session = text, session


class FakeCLI:
    """Scripted replacement for engines.run: each call pops the next action for that provider."""

    def __init__(self, script):
        self.script = script
        self.calls = []

    def __call__(self, provider, cmd, prompt, cwd, guard_log, on_event, stop=None):
        self.calls.append({"provider": provider, "cmd": cmd, "prompt": prompt})
        action = self.script[provider].pop(0)
        return action(cwd, on_event)


def reply(text, session, write=None, tool=None):
    def act(cwd, on_event):
        if tool:
            on_event(("tool",) + tool)
        if write:
            for name, body in write.items():
                with open(os.path.join(cwd, name), "w") as f:
                    f.write(body)
        on_event(("text", text))
        return FakeParser(text, session)
    return act


def fail(msg, write=None, resume_failed=False, session=None):
    def act(cwd, on_event):
        if write:
            for name, body in write.items():
                with open(os.path.join(cwd, name), "w") as f:
                    f.write(body)
        raise TurnError(msg, "partial words", resume_failed=resume_failed, session=session)
    return act


@pytest.fixture
def setup(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(usage, "record_call", lambda p, ok, err="": calls.append((p, ok, err)))
    monkeypatch.setattr(usage, "snapshot", lambda: {"claude": {"available": True, "reasons": []},
                                                   "codex": {"available": True, "reasons": []}})
    monkeypatch.setattr(usage, "preferred_order", lambda c: (["claude", "codex"], {}))
    monkeypatch.setattr(chatmod.guard, "record_turn", lambda c: None)
    cwd = str(tmp_path / "proj")
    os.makedirs(cwd)

    def make(script, state=None, exs=None):
        fake = FakeCLI(script)
        monkeypatch.setattr(engines, "run", fake)
        st = state or chatstore.new_state(cwd, "edit")
        c = chatmod.Chat(st, exs or [], {}, Console(file=io.StringIO()), out=io.StringIO())
        return c, fake
    return make, calls, cwd


def test_fallback_to_other_provider_with_partial_changes(setup):
    make, calls, cwd = setup
    c, fake = make({"claude": [fail("Claude AI usage limit reached", write={"half.py": "x = 1\n"})],
                    "codex": [reply("finished", "thread-1")]})
    text = c.run_turn("build it", first="claude", reason="test")
    assert text == "finished"
    assert [p for p, *_ in calls] == ["claude", "codex"]
    assert calls[0][1] is False and "usage limit" in calls[0][2] and calls[1][1] is True
    second = fake.calls[1]["prompt"]
    assert "claude was answering this message and stopped partway" in second
    assert "added: half.py" in second and "+x = 1" in second and second.rstrip().endswith("build it")
    ex = c.exchanges[-1]
    assert ex["provider"] == "codex" and ex["providers_tried"] == ["claude", "codex"]
    assert c.state["sessions"]["codex"]["id"] == "thread-1" and c.state["last_provider"] == "codex"


def test_both_fail_records_the_turn(setup):
    make, calls, cwd = setup
    c, _ = make({"claude": [fail("boom")], "codex": [fail("bang")]})
    assert c.run_turn("x", first="claude", reason="t") == ""
    assert c.exchanges[-1]["outcome"] == "error" and "bang" in c.exchanges[-1]["text"]


def test_missed_turns_and_other_models_edits_reach_the_next_provider(setup):
    make, calls, cwd = setup
    c, fake = make({"codex": [reply("made app", "t1", write={"app.py": "print('a')\n"},
                                    tool=("Bash", {"command": "python app.py"}, "i1"))],
                    "claude": [reply("looks fine", "s1"), reply("again", "s1")]})
    c.run_turn("write app.py", first="codex", reason="t")
    with open(os.path.join(cwd, "notes.txt"), "w") as f:      # the user edits a file between turns
        f.write("mine\n")
    c.run_turn("review it", first="claude", reason="t")
    p = fake.calls[1]["prompt"]
    assert "turn 1, answered by codex" in p and "write app.py" in p and "made app" in p
    assert "added: app.py" in p and "+print('a')" in p and "Commands codex ran: python app.py" in p
    assert "Re-read them before editing: notes.txt" in p
    assert c.state["seen"] == {"claude": 2, "codex": 1}
    c.run_turn("one more", first="claude", reason="t")
    assert "[mdh context]" not in fake.calls[2]["prompt"]       # nothing missed: no block
    assert c.state["sessions"]["claude"]["started"] is True


def test_resume_restores_both_native_sessions(setup):
    make, calls, cwd = setup
    c, fake = make({"claude": [reply("a", "s")], "codex": [reply("b", "thread-7")]})
    c.run_turn("one", first="claude", reason="t")
    c.run_turn("two", first="codex", reason="t")
    state, exs = chatstore.load(c.state["id"])
    assert len(exs) == 2 and chatstore.last_for(cwd) == c.state["id"]
    c2, fake2 = make({"claude": [reply("c", "s")], "codex": [reply("d", "thread-7")]}, state, exs)
    c2.run_turn("three", first="claude", reason="t")
    c2.run_turn("four", first="codex", reason="t")
    cl, cx = fake2.calls[0]["cmd"], fake2.calls[1]["cmd"]
    assert cl[cl.index("--resume") + 1] == state["sessions"]["claude"]["id"]
    assert cx[:4] == ["codex", "exec", "resume", "thread-7"]
    assert "turn 2, answered by codex" in fake2.calls[0]["prompt"]      # claude missed turn two
    assert "turn 3, answered by claude" in fake2.calls[1]["prompt"]


def test_expired_native_session_falls_back_to_transcript(setup):
    make, calls, cwd = setup
    c, fake = make({"claude": [reply("a", "s")], "codex": []})
    c.run_turn("first", first="claude", reason="t")
    old = c.state["sessions"]["claude"]["id"]
    c2, fake2 = make({"claude": [fail("No conversation found with session ID", resume_failed=True),
                                 reply("ok", "s2")], "codex": []}, c.state, c.exchanges)
    assert c2.run_turn("second", first="claude", reason="t") == "ok"
    retry = fake2.calls[1]
    assert retry["cmd"][retry["cmd"].index("--session-id") + 1] != old    # a new session
    assert "turn 1, answered by claude" in retry["prompt"] and "first" in retry["prompt"]
    assert [x[1] for x in calls] == [True, True]     # the expired session is not a provider failure


def test_passthrough_goes_to_current_provider(setup):
    make, calls, cwd = setup
    c, fake = make({"codex": [reply("ok", "t")], "claude": []})
    c.state["last_provider"] = "codex"
    c.handle("/some-skill arg")
    assert fake.calls[0]["provider"] == "codex" and fake.calls[0]["prompt"].endswith("/some-skill arg")


def test_compact_seeds_both_fresh_sessions(setup):
    make, calls, cwd = setup
    c, fake = make({"claude": [reply("hi", "s"), reply("SUMMARY", "s"), reply("x", "s3")], "codex": [reply("y", "t9")]})
    c.run_turn("hello", first="claude", reason="t")
    old = c.state["sessions"]["claude"]["id"]
    c.cmd_compact([])
    assert c.state["sessions"]["claude"]["id"] != old and c.state["sessions"]["codex"]["id"] is None
    c.run_turn("go on", first="codex", reason="t")
    assert "SUMMARY" in fake.calls[2]["prompt"] and "turn 1" not in fake.calls[2]["prompt"]


def test_start_mode_default_edit_and_flags():
    cfg = {}
    assert chatmod.start_mode(chatmod.parse_args([]), cfg) == "edit"
    assert chatmod.start_mode(chatmod.parse_args(["--dangerously-skip-permissions"]), cfg) == "full"
    assert chatmod.start_mode(chatmod.parse_args(["--mode", "read"]), cfg) == "read"
    a = chatmod.parse_args(["--resume"])
    assert a.resume == "" and chatmod.parse_args(["--resume", "abc"]).resume == "abc"
    assert chatmod.parse_args(["-c"]).cont and chatmod.parse_args(["--continue"]).cont


def test_list_chats_newest_first(setup, tmp_path):
    make, calls, cwd = setup
    ids = []
    for i in range(2):
        c, _ = make({"claude": [reply("r", "s")], "codex": []})
        c.run_turn(f"msg {i}", first="claude", reason="t")
        ids.append(c.state["id"])
        os.utime(chatstore.path(c.state["id"]), (1000 + i, 1000 + i))
    got = [x["id"] for x in chatstore.list_chats(cwd)]
    assert got[:2] == [ids[1], ids[0]]
    s = chatstore.summary(ids[0])
    assert s["first"] == "msg 0" and s["providers"] == ["claude"] and s["cwd"] == cwd
