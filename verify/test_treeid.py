import os
import subprocess

from verify.bundle import SourceInfo
from verify.facts import _extract_source_facts
from verify.treeid import tree_id


def git(*a, cwd, env=None):
    return subprocess.run(["git", *a], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def write(root, files):
    for path, data in files.items():
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return str(root)


def test_matches_ls_files_into_sha256_index(tmp_path):
    src = tmp_path / "src"
    write(src, {"app.py": b"print(1)\n", "lib/util.py": b"x = 2\n", "run.sh": b"#!/bin/sh\n"})
    os.chmod(src / "run.sh", 0o755)
    os.symlink("app.py", src / "link.py")
    git("init", "-q", cwd=src)
    git("add", "-A", cwd=src)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x", cwd=src)
    sha1_tree = git("rev-parse", "HEAD^{tree}", cwd=src)

    scratch = tmp_path / "r"
    git("init", "-q", "--object-format=sha256", str(scratch), cwd=tmp_path)
    env = {**os.environ, "GIT_DIR": str(scratch / ".git")}
    files = subprocess.run(["git", "ls-files", "-z"], cwd=src, check=True, capture_output=True).stdout
    subprocess.run(["git", "--work-tree=.", "update-index", "--add", "-z", "--stdin"],
                   cwd=src, env=env, input=files, check=True)
    expected = git("write-tree", cwd=src, env=env)

    assert tree_id(str(src)) == expected
    assert len(expected) == 64 and len(sha1_tree) == 40


def test_exec_bit_and_ignored_files_count(tmp_path):
    base = {"a.sh": b"echo\n", ".gitignore": b"secret\n"}
    plain = tree_id(write(tmp_path / "p", base))
    os.chmod(tmp_path / "p" / "a.sh", 0o755)
    assert tree_id(str(tmp_path / "p")) != plain
    assert tree_id(write(tmp_path / "q", {**base, "secret": b"deployed\n"})) != plain


def test_old_unframed_encoding_collision_is_distinct(tmp_path):
    # The removed compute_tree_hash fed path\0content with no framing, so these two hashed alike.
    one = tree_id(write(tmp_path / "one", {"a": b"x" + b"b\0y"}))
    two = tree_id(write(tmp_path / "two", {"a": b"x", "b": b"y"}))
    assert one != two


def test_source_facts_reject_sha1_tree_ids():
    old = _extract_source_facts(SourceInfo(tree_hash="ab" * 20, tree_hash_kind="git"))
    assert "SHA-256 git tree ID" in old.error
    mislabeled = _extract_source_facts(SourceInfo(tree_hash="ab" * 32, tree_hash_kind="git"))
    assert mislabeled.error
    ok = _extract_source_facts(SourceInfo(tree_hash="ab" * 32, tree_hash_kind="git-sha256"))
    assert ok.error == ""


def test_gitattributes_cannot_rewrite_hashed_bytes(tmp_path):
    attrs = {".gitattributes": b"* ident text\n"}
    a = tree_id(write(tmp_path / "a", {**attrs, "f": b"$Id: one $\r\n"}))
    b = tree_id(write(tmp_path / "b", {**attrs, "f": b"$Id: two $\r\n"}))
    c = tree_id(write(tmp_path / "c", {**attrs, "f": b"$Id: one $\n"}))
    assert len({a, b, c}) == 3


def test_nested_git_dir_is_refused(tmp_path):
    root = write(tmp_path / "n", {"vendor/x/.git/HEAD": b"ref: refs/heads/main\n", "vendor/x/evil.js": b"1"})
    try:
        tree_id(root)
    except ValueError as e:
        assert "nested .git" in str(e)
    else:
        raise AssertionError("nested .git was hashed")


def test_image_kind_carries_no_source_error():
    facts = _extract_source_facts(SourceInfo(repo="image://nginx", tree_hash="image-nginx-alpine", tree_hash_kind="image"))
    assert facts.error == ""
    unlabeled = _extract_source_facts(SourceInfo(tree_hash="ab" * 32, tree_hash_kind=""))
    assert unlabeled.error
