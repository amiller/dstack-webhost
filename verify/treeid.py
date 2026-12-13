"""SHA-256 git tree ID of a directory: what an app's tree_hash commits to.

Git's own tree encoding (paths, modes, symlinks, file contents) under SHA-256,
computed by indexing the files into a scratch SHA-256 repository and running
`git write-tree`. Works on any directory, git checkout or not, with stock git
>= 2.29. Every file under the directory is hashed as raw bytes: ignore rules,
.gitattributes filters, eol conversion and ident expansion are all switched off,
and user/system git config is ignored. A .git anywhere below the root is refused,
since git would record it as a submodule link and skip its contents. For a fresh
clone (made without global config) this equals the commit's checked-out files.

Equivalent shell, run inside the directory:
    S=$(mktemp -d); git init -q --object-format=sha256 $S/r
    export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
    echo '* -text -ident -filter -working-tree-encoding' > $S/r/.git/info/attributes
    GIT_DIR=$S/r/.git GIT_WORK_TREE=. git add -A -f
    GIT_DIR=$S/r/.git git write-tree

Imported by the attested daemon, so stdlib only.
"""

import os
import subprocess
import sys
import tempfile


RAW = "* -text -ident -filter -working-tree-encoding\n"


def tree_id(directory: str) -> str:
    for root, dirs, files in os.walk(directory):
        if root != directory and ".git" in dirs + files:
            raise ValueError(f"nested .git under {root}: git would hash it as a submodule link")
        if root == directory and ".git" in dirs:
            dirs.remove(".git")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_DIR": os.path.join(tmp, ".git"), "GIT_WORK_TREE": directory,
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        run = lambda *a: subprocess.run(["git", *a], env=env, cwd=directory, check=True,
                                        capture_output=True, text=True).stdout.strip()
        run("init", "-q", "--object-format=sha256")
        with open(os.path.join(tmp, ".git", "info", "attributes"), "w") as f:
            f.write(RAW)
        run("add", "-A", "-f")
        return run("write-tree")


if __name__ == "__main__":
    print(tree_id(sys.argv[1]))
