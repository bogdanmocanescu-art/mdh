"""mdh --resume lists and continues Claude Code and Codex conversations of this folder (read only)."""
import hashlib
import io
import os
import shutil

import pytest
from rich.console import Console

from mdh import chatstore, engines, external
from mdh import chat as chatmod

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def digest(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


@pytest.fixture
def homes(tmp_path, monkeypatch):
    cwd = "/work/proj"
    cp = tmp_path / "claude" / external.claude_slug(cwd)
    cp.mkdir(parents=True)
    shutil.copy(os.path.join(FIX, "claude_project.jsonl"), cp / "c0ffee00-1111-2222-3333-444455556666.jsonl")
    # a conversation from another folder that maps to the same slug must not show
    other = (cp / "deadbeef-0000-0000-0000-000000000000.jsonl")
    other.write_text(open(os.path.join(FIX, "claude_project.jsonl")).read().replace("/work/proj", "/work-proj"))
    cs = tmp_path / "codex" / "2026" / "12" / "12"
    cs.mkdir(parents=True)
    shutil.copy(os.path.join(FIX, "codex_rollout.jsonl"), cs / "rollout-2026-12-12T10-00-00-01aa-codex-thread.jsonl")
    (cs / "rollout-other.jsonl").write_text('{"type":"session_meta","payload":{"id":"zz","cwd":"/elsewhere"}}\n')
    monkeypatch.setattr(external, "CLAUDE_PROJECTS", str(tmp_path / "claude"))
    monkeypatch.setattr(external, "CODEX_SESSIONS", str(tmp_path / "codex"))
    monkeypatch.setattr(chatstore, "CHATS", str(tmp_path / "chats"))     # each test: its own saved chats
    return cwd, cp, cs


def test_slug_matches_claude_code():
    assert external.claude_slug("/home/user/my.proj") == "-home-user-my-proj"


def test_lists_both_sources_with_first_real_message(homes):
    cwd, cp, cs = homes
    cl = external.list_claude(cwd)
    cx = external.list_codex(cwd)
    assert [(c["id"], c["first"]) for c in cl] == [("c0ffee00-1111-2222-3333-444455556666", "Plan the parser rewrite")]
    assert [(c["id"], c["first"]) for c in cx] == [("01aa-codex-thread", "Fix the failing test")]
    assert external.list_claude(cwd, exclude={"c0ffee00-1111-2222-3333-444455556666"}) == []


def test_transcript_to_exchanges(homes):
    cwd, cp, cs = homes
    msgs = external.claude_messages(str(cp / "c0ffee00-1111-2222-3333-444455556666.jsonl"))
    exs = external.as_exchanges(msgs, "claude")
    assert [e["user"] for e in exs] == ["Plan the parser rewrite", "Go ahead with step 1"]
    assert exs[0]["text"] == "Plan: split lexer and parser.\n\nRead the file; ready." and exs[1]["text"] == "Step 1 done."


def test_import_claude_conversation_then_codex_gets_catchup(homes, monkeypatch, tmp_path):
    cwd, cp, cs = homes
    path = cp / "c0ffee00-1111-2222-3333-444455556666.jsonl"
    before = digest(path)
    item = external.list_claude(cwd)[0]
    state, exs = chatstore.import_external(item, "edit")
    assert state["sessions"]["claude"] == {"id": "c0ffee00-1111-2222-3333-444455556666", "started": True}
    assert state["seen"] == {"claude": 2, "codex": 0} and len(exs) == 2
    assert digest(path) == before                     # read only
    os.makedirs(cwd, exist_ok=True) if os.access("/", os.W_OK) else None
    real_cwd = str(tmp_path / "proj")
    os.makedirs(real_cwd)
    state["cwd"] = real_cwd
    c = chatmod.Chat(state, exs, {}, Console(file=io.StringIO()), out=io.StringIO())
    prompts = []

    class P:
        text, session = "ok", "th-new"
    monkeypatch.setattr(engines, "run", lambda p, cmd, prompt, *a, **k: prompts.append((p, cmd, prompt)) or P())
    monkeypatch.setattr(chatmod.usage, "record_call", lambda *a, **k: None)
    monkeypatch.setattr(chatmod.guard, "record_turn", lambda x: None)
    c.run_turn("continue", first="claude", reason="t")
    c.run_turn("now you", first="codex", reason="t")
    claude_cmd, codex_prompt = prompts[0][1], prompts[1][2]
    assert claude_cmd[claude_cmd.index("--resume") + 1] == "c0ffee00-1111-2222-3333-444455556666"
    assert "[mdh context]" not in prompts[0][2]       # claude has its own transcript
    assert "Plan the parser rewrite" in codex_prompt and "Step 1 done." in codex_prompt


def test_import_codex_session(homes):
    cwd, cp, cs = homes
    state, exs = chatstore.import_external(external.list_codex(cwd)[0], "edit")
    assert state["sessions"]["codex"]["id"] == "01aa-codex-thread" and state["seen"]["codex"] == 1
    assert exs[0]["text"] == "Fixed: off-by-one in lexer.py." and state["sessions"]["claude"]["started"] is False


def test_choices_merge_and_hide_mdh_own_sessions(homes, monkeypatch):
    cwd, cp, cs = homes
    state, _ = chatstore.import_external(external.list_claude(cwd)[0], "edit")
    got = chatstore.choices(cwd)
    srcs = [(g["source"], g["id"]) for g in got]
    assert ("mdh", state["id"]) in srcs
    assert ("claude", "c0ffee00-1111-2222-3333-444455556666") not in srcs   # now an mdh chat: listed once
    assert ("codex", "01aa-codex-thread") in srcs
    assert [g["mtime"] for g in got] == sorted([g["mtime"] for g in got], reverse=True)


def test_import_reads_only_the_tail_and_masks_secrets(tmp_path):
    import json
    p = tmp_path / "big.jsonl"
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    with open(p, "w") as f:
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "OLDEST message"}}) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 5000}]}}) + "\n")
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "use token " + secret}}) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}}) + "\n")
    msgs = external.claude_messages(str(p), tail=3000)      # lands inside the long line: skipped
    assert [m[1] for m in msgs][0].startswith("use token") and not any("OLDEST" in m[1] for m in msgs)
    exs = external.as_exchanges(msgs, "claude")
    assert secret not in json.dumps(exs) and "[REDACTED]" in exs[0]["user"]
