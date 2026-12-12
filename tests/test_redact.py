from mdh import changes, redact


def test_patterns_masked():
    gh = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    ant = "sk-ant-" + "api03-abcdefghijklmnopqrstuvwxyz012345"
    aws = "AKIA" + "ABCDEFGHIJKLMNOP"
    text = (f"curl -H 'Authorization: Bearer {gh}' x\nANTHROPIC_API_KEY={ant}\n{aws}\n"
            "postgres://app:hunter2secret@db/x\npassword: s3cretvalue\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----\n")
    out = redact.redact(text)
    for s in (gh, ant, aws, "hunter2secret", "s3cretvalue", "MIIabc"):
        assert s not in out, s
    assert "ANTHROPIC_API_KEY=" in out and "postgres://app:" in out


def test_plain_text_untouched():
    t = "def f(token_count):\n    return token_count + 1\nprint('hello world')\n"
    assert redact.redact(t) == t


def test_sensitive_names():
    for n in (".env", ".env.local", "prod.env", "server.pem", "id_ed25519", "id_rsa.pub", "tls.key", "credentials.json"):
        assert redact.is_sensitive("a/b/" + n), n
    for n in ("app.py", "README.md", "keyboard.py", "environment.md"):
        assert not redact.is_sensitive(n), n


def test_sensitive_file_contents_withheld_and_diff_redacted(tmp_path):
    d = str(tmp_path)
    before = changes.snapshot(d, root=changes.NO_ROOT)
    (tmp_path / ".env").write_text("API_KEY=supersecretvalue123\n")
    (tmp_path / "app.py").write_text("TOKEN = 'ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8'\n")
    ch = changes.build(before, changes.snapshot(d, root=changes.NO_ROOT), changes.ContentCache())
    got = {f["path"]: f["diff"] for f in ch["files"]}
    assert got[".env"].startswith("added (contents withheld")
    assert "supersecretvalue123" not in str(ch) and "a1B2c3D4" not in str(ch)
