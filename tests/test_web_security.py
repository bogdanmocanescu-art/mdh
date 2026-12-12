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
    c = webopen.new_code()
    st, body = call(srv, "/api/login", {"code": c}, host="localhost")
    assert st == 200 and json.loads(body)["token"] == server.TOKEN
    assert call(srv, "/api/login", {"code": c}, host="localhost")[0] == 401
    assert call(srv, "/api/login", {"code": "guess"}, host="localhost")[0] == 401


def test_expired_code_refused(srv):
    c = webopen.new_code()
    d = json.load(open(webopen.LOGIN_PATH))
    d["ts"] -= webopen.TTL + 1
    json.dump(d, open(webopen.LOGIN_PATH, "w"))
    assert call(srv, "/api/login", {"code": c}, host="localhost")[0] == 401


def test_cli_binaries_cannot_be_set_over_the_api(srv):
    st, body = call(srv, "/api/config", {"claude_bin": "/bin/sh"}, token=server.TOKEN, host="localhost")
    assert st == 403 and db.load_config()["claude_bin"] == "claude"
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
