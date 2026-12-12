import os
import subprocess

from mdh import changes


def git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def repo(tmp_path):
    d = str(tmp_path / "r")
    os.makedirs(d)
    git(d, "init", "-q")
    write(os.path.join(d, "a.py"), "one\ntwo\n")
    write(os.path.join(d, "gone.txt"), "bye\n")
    write(os.path.join(d, "dirty.md"), "v1\n")
    git(d, "add", ".")
    git(d, "commit", "-qm", "init")
    write(os.path.join(d, "dirty.md"), "v2\n")      # already dirty before the turn
    return d


def test_git_turn_diff_is_exactly_this_turn(tmp_path):
    d = repo(tmp_path)
    before = changes.snapshot(d)
    assert before["kind"] == "git"
    write(os.path.join(d, "a.py"), "one\nTWO\n")         # clean -> modified
    write(os.path.join(d, "dirty.md"), "v3\n")           # dirty -> dirtier: diff from v2, not HEAD
    write(os.path.join(d, "new", "b.py"), "print(1)\n")  # untracked, made by a shell command
    os.remove(os.path.join(d, "gone.txt"))
    after = changes.snapshot(d)
    ch = changes.build(before, after)
    got = {f["path"]: f for f in ch["files"]}
    assert set(got) == {"a.py", "dirty.md", "new/b.py", "gone.txt"}
    assert got["a.py"]["how"] == "modified" and "-two" in got["a.py"]["diff"] and "+TWO" in got["a.py"]["diff"]
    assert "-v2" in got["dirty.md"]["diff"] and "+v3" in got["dirty.md"]["diff"] and "v1" not in got["dirty.md"]["diff"]
    assert got["new/b.py"]["how"] == "added" and "+print(1)" in got["new/b.py"]["diff"]
    assert got["gone.txt"]["how"] == "deleted" and "-bye" in got["gone.txt"]["diff"]


def test_git_no_change_means_no_files(tmp_path):
    d = repo(tmp_path)
    s = changes.snapshot(d)
    assert changes.build(s, changes.snapshot(d))["files"] == []


def test_dir_mode_added_modified_deleted_and_cache(tmp_path):
    d = str(tmp_path / "plain")
    write(os.path.join(d, "x.txt"), "a\n")
    write(os.path.join(d, "y.txt"), "keep\n")
    write(os.path.join(d, "node_modules", "big.js"), "skip\n")
    before = changes.snapshot(d)
    assert before["kind"] == "dir" and "node_modules/big.js" not in before["stat"]
    write(os.path.join(d, "x.txt"), "a\nb\n")
    write(os.path.join(d, "z.txt"), "new\n")
    os.remove(os.path.join(d, "y.txt"))
    os.utime(os.path.join(d, "x.txt"), ns=(1, 1))
    cache = {}
    ch = changes.build(before, changes.snapshot(d), cache)
    got = {f["path"]: f for f in ch["files"]}
    assert got["z.txt"]["how"] == "added" and "+new" in got["z.txt"]["diff"]
    assert got["y.txt"]["how"] == "deleted"
    assert got["x.txt"]["how"] == "modified" and got["x.txt"]["diff"].startswith("(no earlier copy")
    assert cache["x.txt"] == "a\nb\n"                    # kept for the next turn's diff
    before2 = changes.snapshot(d)
    write(os.path.join(d, "x.txt"), "a\nc\n")
    os.utime(os.path.join(d, "x.txt"), ns=(2, 2))
    ch2 = changes.build(before2, changes.snapshot(d), cache)
    assert "-b" in ch2["files"][0]["diff"] and "+c" in ch2["files"][0]["diff"]


def test_dir_walk_cap_is_reported_and_not_read_as_deletions(tmp_path):
    d = str(tmp_path / "many")
    for i in range(30):
        write(os.path.join(d, f"f{i:02}.txt"), "x")
    full = changes.snapshot(d)
    capped = changes._dir_snapshot(d, 10, 5)
    assert capped["capped"] and len(capped["stat"]) == 10
    assert changes.changed_paths(full, capped) == []     # unseen != deleted when capped
    assert changes.build(full, capped)["capped"] is True


def test_cli_state_files_ignored(tmp_path):
    d = str(tmp_path / "home")
    write(os.path.join(d, ".claude.json"), "{}")
    write(os.path.join(d, ".codex", "x"), "{}")
    assert changes.snapshot(d)["stat"] == {}


def test_truncation_per_file_and_total(tmp_path):
    d = repo(tmp_path)
    before = changes.snapshot(d)
    for i in range(6):
        write(os.path.join(d, f"big{i}.txt"), "".join(f"line {n}\n" for n in range(600)))
    ch = changes.build(before, changes.snapshot(d), per_file=500, total=1500)
    diffs = [f["diff"] for f in ch["files"]]
    assert all(len(x) < 700 for x in diffs)
    assert "truncated; read the file" in diffs[0]
    assert ch["truncated"] and any("budget is used up" in x for x in diffs)
    assert sum(len(x) for x in diffs) < 1500 + 700


def test_short_list():
    assert changes.short_list(["a/x.py", "b.md"]) == "x.py, b.md"
    assert changes.short_list(["1", "2", "3", "4", "5", "6"]) == "1, 2, 3, 4 (+2 more)"
