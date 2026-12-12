#!/usr/bin/env python3
"""Install MDH (Model Dual Harness) for the current user.

  python3 install.py               venv + dependencies, the `mdh` launcher, systemd user units for the web app
  python3 install.py --no-systemd  skip the systemd units (the `mdh` chat does not need them)
  python3 install.py --uninstall   remove the launcher and the units (data/ and .venv are kept)
  python3 install.py --force       also replace a launcher or unit file that this installer did not write

The web app indexes Markdown files: within a few minutes of install the rescan timer starts a full scan of
the folders in data/config.json "roots" (default "/", the whole disk, skipping /proc, /sys, /dev and
pseudo filesystems), at low CPU and disk priority. To index less, change "roots" (in the web app's Index tab
or in data/config.json) before or after installing; use --no-systemd to skip the web app and scans entirely.

What it writes:
  <repo>/.venv                         Python environment with rich and signafaide (uv if found, else venv+pip)
  ~/.local/bin/mdh                     launcher for the terminal chat
  ~/.config/systemd/user/md-harness.service          the web app on http://127.0.0.1:7788
  ~/.config/systemd/user/md-harness-rescan.service   twice-daily rescan of the file index
  ~/.config/systemd/user/md-harness-rescan.timer
Paths come from where this repo is and from $HOME; nothing is hardcoded. Re-running is safe."""
import os
import shlex
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
VENV = os.path.join(HERE, ".venv")
VPY = os.path.join(VENV, "bin", "python")
BIN_DIR = os.path.join(HOME, ".local", "bin")
LAUNCHER = os.path.join(BIN_DIR, "mdh")
UNIT_DIR = os.path.join(HOME, ".config", "systemd", "user")
UNITS = ("md-harness.service", "md-harness-rescan.service", "md-harness-rescan.timer")
MARKER = "mdh-install-marker: written by MDH install.py; re-running it replaces this file"


def ours(path):
    """True if the file is absent or carries this installer's marker line."""
    try:
        with open(path, errors="replace") as f:
            return MARKER in f.read()
    except FileNotFoundError:
        return True
    except OSError:
        return False


def refuse(path):
    sys.exit(f"{path} exists and was not written by this installer (no marker line). Not touching it.\n"
             f"Move it away, or run python3 install.py --force to replace it.")


def service_path():
    """PATH for the service: where `claude` and `codex` live on this machine, then the usual places."""
    dirs = []
    for exe in ("claude", "codex", "node"):
        p = shutil.which(exe)
        if p:
            dirs.append(os.path.dirname(p))
    dirs += [BIN_DIR, "/usr/local/bin", "/usr/bin", "/bin"]
    out = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return ":".join(out)


def units(py):
    q = shlex.quote
    return {
        "md-harness.service": f"""# {MARKER}
[Unit]
Description=MDH (Model Dual Harness) web app: file index, scenarios and subscription usage

[Service]
WorkingDirectory={HERE}
Environment=PATH={service_path()}
Environment=PYTHONUNBUFFERED=1
ExecStart={q(py)} -m mdh.server
Restart=on-failure
RestartSec=5
MemoryMax=2G
Nice=5

[Install]
WantedBy=default.target
""",
        "md-harness-rescan.service": f"""# {MARKER}
[Unit]
Description=MDH (Model Dual Harness) twice-daily rescan (09:00/21:00, catches up when missed or failed)
Wants=md-harness.service
After=md-harness.service

[Service]
Type=oneshot
ExecStart={q(py)} {q(os.path.join(HERE, "rescan.py"))}
TimeoutStartSec=4h
""",
        "md-harness-rescan.timer": f"""# {MARKER}
[Unit]
Description=MDH (Model Dual Harness): check hourly and at login whether a rescan is due

[Timer]
OnStartupSec=5min
OnCalendar=hourly
Persistent=true
RandomizedDelaySec=2min

[Install]
WantedBy=timers.target
""",
    }


def make_venv():
    if sys.version_info < (3, 10):
        sys.exit("MDH needs Python 3.10 or newer.")
    req = os.path.join(HERE, "requirements.txt")
    uv = shutil.which("uv")
    if uv:
        if not os.path.exists(VPY):
            subprocess.run([uv, "venv", VENV, "--python", sys.executable], check=True)
        subprocess.run([uv, "pip", "install", "--python", VPY, "-r", req], check=True)
    else:
        if not os.path.exists(VPY):
            subprocess.run([sys.executable, "-m", "venv", VENV], check=True)
        subprocess.run([VPY, "-m", "pip", "install", "-q", "-r", req], check=True)
    print(f"python environment: {VENV}")


def write_launcher(force=False):
    os.makedirs(BIN_DIR, exist_ok=True)
    if not force and not ours(LAUNCHER):
        refuse(LAUNCHER)
    body = (f"#!/bin/sh\n# MDH (Model Dual Harness) terminal chat.\n# {MARKER}\n"
            f"exec {shlex.quote(VPY)} {shlex.quote(os.path.join(HERE, 'bin', 'mdh'))} \"$@\"\n")
    tmp = LAUNCHER + ".tmp"
    with open(tmp, "w") as f:
        f.write(body)
    os.chmod(tmp, 0o755)
    os.replace(tmp, LAUNCHER)
    print(f"launcher: {LAUNCHER}")
    if BIN_DIR not in os.environ.get("PATH", "").split(":"):
        print(f"note: {BIN_DIR} is not on your PATH; add it to run `mdh` from any folder")


def write_units(force=False):
    if not shutil.which("systemctl"):
        print("systemctl not found: skipped the web app units (start it by hand: .venv/bin/python -m mdh.server)")
        return
    os.makedirs(UNIT_DIR, exist_ok=True)
    for name in UNITS:
        if not force and not ours(os.path.join(UNIT_DIR, name)):
            refuse(os.path.join(UNIT_DIR, name))
    for name, text in units(VPY).items():
        with open(os.path.join(UNIT_DIR, name), "w") as f:
            f.write(text)
        print(f"unit: {os.path.join(UNIT_DIR, name)}")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "md-harness.service", "md-harness-rescan.timer"],
                   check=False)
    print("web app: open it with `mdh web` (restart after an update: systemctl --user restart md-harness.service)")


def uninstall():
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", "md-harness.service", "md-harness-rescan.timer"],
                       check=False)
    for path in [LAUNCHER] + [os.path.join(UNIT_DIR, n) for n in UNITS]:
        if not ours(path):
            print(f"kept {path}: it was not written by this installer")
            continue
        try:
            os.remove(path)
            print(f"removed {path}")
        except OSError:
            pass
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"kept: {os.path.join(HERE, 'data')} (your index, chats, signafAIde records) and {VENV}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if "-h" in a or "--help" in a:
        print(__doc__)
    elif "--uninstall" in a:
        uninstall()
    else:
        force = "--force" in a
        if "--no-systemd" not in a:
            print("Note: the web app indexes Markdown files. A few minutes after install a full scan of the folders in\n"
                  "data/config.json \"roots\" starts (default \"/\", the whole disk) at low priority. Change \"roots\" to\n"
                  "index less, or install with --no-systemd for the chat only.\n")
        make_venv()
        write_launcher(force)
        if "--no-systemd" not in a:
            write_units(force)
        print("\nDone. Run `mdh` in any folder; `mdh --help` for options.")
