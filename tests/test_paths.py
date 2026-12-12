import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_base_is_derived_from_package_location():
    from mdh import db
    assert db.BASE == ROOT


def test_data_default_and_override():
    code = "from mdh import db; print(db.DATA)"
    env = {k: v for k, v in os.environ.items() if k != "MDH_DATA"}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True).stdout.strip()
    assert out == os.path.join(ROOT, "data")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**env, "MDH_DATA": "/x/y"},
                         capture_output=True, text=True).stdout.strip()
    assert out == "/x/y"


def test_install_units_use_repo_and_home(monkeypatch):
    sys.path.insert(0, ROOT)
    import install
    u = install.units("/venv/bin/python")
    svc = u["md-harness.service"]
    assert f"WorkingDirectory={ROOT}" in svc and "ExecStart=/venv/bin/python -m mdh.server" in svc
    assert os.path.join(ROOT, "rescan.py") in u["md-harness-rescan.service"]
    assert "MDH (Model Dual Harness)" in svc
    path = [l for l in svc.splitlines() if l.startswith("Environment=PATH=")][0]
    assert os.path.join(os.path.expanduser("~"), ".local", "bin") in path


def test_no_personal_paths_in_source():
    bad = (ROOT, os.path.expanduser("~"))   # this checkout's own location and the user's home
    files = ["install.py", "rescan.py", "open.sh", os.path.join("bin", "mdh")]
    files += [os.path.join("mdh", n) for n in os.listdir(os.path.join(ROOT, "mdh")) if n.endswith((".py", ".html"))]
    for f in files:
        with open(os.path.join(ROOT, f)) as fh:
            text = fh.read()
        for b in bad:
            assert b not in text, f"{b} in {f}"


def test_guard_hook_command_points_at_this_repo():
    from mdh import guard
    assert guard.hook_command("claude").endswith(f"-I {ROOT}/bin/mdh-guard-hook claude")
