"""Finding 2: the web app's token, config, read and write paths."""
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from mdh import db, runner, server, webopen


@pytest.fixture(scope="module")
def srv():
    from http.server import ThreadingHTTPServer
    db.init()
    server.TOKEN = server.token()
    s = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


def call(url, path, body=None, token=None, host=None):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-MDH-Token", token)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_page_has_no_token_and_login_code_works_once(srv):
    code, page = call(srv, "/", host="localhost")
    assert code == 200 and server.TOKEN not in page and "__MDH_TOKEN__" not in page
    c, redirect = webopen.new_code()
    assert c in open(redirect).read() and oct(os.stat(redirect).st_mode & 0o777) == "0o600"
    assert c not in redirect                                  # the path handed to the browser holds no secret
    st, body = call(srv, "/api/login", {"code": c}, host="localhost")
    tok = json.loads(body)["token"]
    assert st == 200 and tok != server.TOKEN                  # a session token, not the long-lived one
    assert not os.path.exists(redirect)                       # deleted once used
    assert call(srv, "/api/login", {"code": c}, host="localhost")[0] == 401
    assert call(srv, "/api/stats", token=tok, host="localhost")[0] == 200
    assert call(srv, "/api/stats", token=server.TOKEN, host="localhost")[0] == 200   # local programs still work


def test_each_login_gets_its_own_token_and_old_ones_expire(srv, monkeypatch):
    toks = []
    for _ in range(server.MAX_SESSIONS + 1):
        c, _ = webopen.new_code()
        toks.append(json.loads(call(srv, "/api/login", {"code": c})[1])["token"])
    assert len(set(toks)) == len(toks)
    assert call(srv, "/api/stats", token=toks[0])[0] == 401        # pushed out by newer logins
    assert call(srv, "/api/stats", token=toks[-1])[0] == 200
    monkeypatch.setattr(server.time, "time", lambda: 10 ** 12)    # far future: every session expired
    assert not server.token_ok(toks[-1]) and server.token_ok(server.TOKEN)


def test_wrong_guess_burns_the_code_and_claim_is_atomic(srv):
    c, _ = webopen.new_code()
    assert call(srv, "/api/login", {"code": "guess"})[0] == 401
    assert call(srv, "/api/login", {"code": c})[0] == 401          # one attempt per code, right or wrong
    c, _ = webopen.new_code()
    results = []
    threads = [threading.Thread(target=lambda: results.append(webopen.take_code(c))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1


def test_cross_origin_post_refused(srv):
    c, _ = webopen.new_code()
    req = urllib.request.Request(srv + "/api/login", data=json.dumps({"code": c}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Origin": "https://evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 403
    assert webopen.take_code(c)                                    # the code was not burned by it


def test_cleanup_removes_stale_pages():
    c, page = webopen.new_code()
    old = os.path.getmtime(page) - webopen.TTL - 5
    os.utime(page, (old, old))
    os.utime(webopen.LOGIN_PATH, (old, old))
    webopen.cleanup()
    assert not os.path.exists(page) and not os.path.exists(webopen.LOGIN_PATH)


def test_browser_args_hold_no_code(monkeypatch):
    seen = []
    monkeypatch.setattr(webopen.urllib.request, "urlopen", lambda *a, **k: type("R", (), {"close": lambda s: None})())
    monkeypatch.setattr(webopen.shutil, "which", lambda exe: "/usr/bin/" + exe if exe == "google-chrome" else None)
    monkeypatch.setattr(webopen.subprocess, "Popen", lambda args, **k: seen.append(args))
    webopen.main()
    code = json.load(open(webopen.LOGIN_PATH))["code"]
    assert seen and not any(code in a for a in seen[0]) and seen[0][1].startswith("--app=file://")


def test_expired_code_refused(srv):
    c, _ = webopen.new_code()
    d = json.load(open(webopen.LOGIN_PATH))
    d["ts"] -= webopen.TTL + 1
    json.dump(d, open(webopen.LOGIN_PATH, "w"))
    assert call(srv, "/api/login", {"code": c}, host="localhost")[0] == 401


def test_cli_binaries_and_index_scope_cannot_be_set_over_the_api(srv):
    st, body = call(srv, "/api/config", {"claude_bin": "/bin/sh"}, token=server.TOKEN, host="localhost")
    assert st == 403 and db.load_config()["claude_bin"] == "claude"
    for k, v in (("roots", ["/home"]), ("extensions", [".bashrc", ""]), ("exclude_paths", []),
                 ("chat_default_mode", "full"), ("chat_claude_mcp", True)):
        assert call(srv, "/api/config", {k: v}, token=server.TOKEN)[0] == 403, k
    assert db.load_config()["roots"] == ["/"]
    st, _ = call(srv, "/api/config", {"claude_bin": "claude", "workers": 1}, token=server.TOKEN, host="localhost")
    assert st == 200


def test_save_outside_index_refused(srv, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    st, _ = call(srv, "/api/file/save", {"path": str(victim), "content": "owned"}, token=server.TOKEN, host="localhost")
    assert st == 403 and victim.read_text() == "keep"


def test_checked_target_rules(tmp_path):
    con = db.connect()
    real = tmp_path / "a.md"
    real.write_text("x")
    link = tmp_path / "l.md"
    link.symlink_to(real)
    for p in (str(real), str(link)):
        db.upsert_file(con, p, 1, 1, "t", "x", 0)
    con.commit()
    assert runner.checked_target(con, str(real)) == str(real)
    for bad in (str(link), str(tmp_path / "x" / ".." / "a.md"), "a.md", str(tmp_path / "other.md")):
        with pytest.raises(PermissionError):
            runner.checked_target(con, bad)
    # indexed but not Markdown, or under a dot-folder / a dot-file: refused even though indexed
    rc = tmp_path / "bashrc.md.sh"
    hidden = tmp_path / ".config" / "x.md"
    dotfile = tmp_path / ".notes.md"
    hidden.parent.mkdir()
    for f in (rc, hidden, dotfile):
        f.write_text("x")
        db.upsert_file(con, str(f), 1, 1, "t", "x", 0)
    con.commit()
    for bad in (rc, hidden, dotfile):
        with pytest.raises(PermissionError):
            runner.checked_target(con, str(bad))
    up = tmp_path / "Notes.MARKDOWN"
    up.write_text("x")
    db.upsert_file(con, str(up), 1, 1, "t", "x", 0)
    con.commit()
    assert runner.checked_target(con, str(up)) == str(up)
    con.close()


def test_selector_paths_must_be_indexed(tmp_path):
    con = db.connect()
    inside = tmp_path / "in.md"
    inside.write_text("x")
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    db.upsert_file(con, str(inside), 1, 1, "t", "x", 0)
    con.commit()
    sc = {"selector": json.dumps({"paths": [str(inside), str(outside), "/etc/passwd"]}), "mode": "ask"}
    assert runner.resolve_files(con, sc, "", 50) == [str(inside)]
    con.close()


def test_backup_stays_inside_and_is_private(tmp_path):
    f = tmp_path / "n.md"
    f.write_text("x")
    dest = runner.backup(str(f))
    assert dest.startswith(os.path.realpath(runner.BACKUPS) + os.sep) and oct(os.stat(dest).st_mode & 0o777) == "0o600"
    for bad in ("../../etc/passwd", str(tmp_path) + "/../x"):
        with pytest.raises(PermissionError):
            runner.backup(bad)


def test_token_file_private():
    assert oct(os.stat(server.TOKEN_PATH).st_mode & 0o777) == "0o600"
    assert oct(os.stat(db.DATA).st_mode & 0o777) == "0o700"
