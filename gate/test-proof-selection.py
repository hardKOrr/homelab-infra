#!/usr/bin/env python3
"""Check that gate/test.sh runs the proofs gate/proofs/active lists and no others.

Builds a scratch tree with the real test.sh, proofs.py and repo_root.py, one permanent
suite and several proofs, then checks: a listed proof runs and an unlisted one does not;
empty and comment-only lists select no proofs while the permanent suite still runs;
invalid entries fail `proofs.py check` with their line number; a failing selected proof
fails the gate; and every selected proof runs exactly once across all shards combined,
duplicate entries included.

Guards against: gate/test.sh running an unlisted proof, skipping a listed one or ignoring an invalid list entry.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import ROOT  # noqa: E402
SHARDS = 3


def build(tmp: Path) -> Path:
    tree = tmp / "tree"
    (tree / "gate/fixtures").mkdir(parents=True)
    (tree / "gate/proofs/w1").mkdir(parents=True)
    (tree / "ansible/playbooks").mkdir(parents=True)
    (tree / "ansible/playbooks/p.yml").write_text("[]\n")
    (tree / "gate/fixtures/localhost.ini").write_text("localhost\n")
    for name in ("test.sh", "proofs.py", "repo_root.py"):
        shutil.copy(ROOT / "gate" / name, tree / "gate" / name)
    marker = 'echo "$0" >> "$RUNLOG"\n'
    (tree / "gate/test-perm.sh").write_text("#!/bin/bash\n" + marker)
    for name in ("a", "b", "c", "d"):
        (tree / f"gate/proofs/w1/test-{name}.sh").write_text("#!/bin/bash\n" + marker)
    (tree / "gate/proofs/w1/test-owner's.sh").write_text("#!/bin/bash\n" + marker)
    (tree / "gate/proofs/gate").mkdir()
    shutil.copy(ROOT / "gate/repo_root.py", tree / "gate/repo_root.py")
    (tree / "gate/proofs/gate/test-nested.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents"
        ' if (p / "repo_root.py").is_file())))\n'
        "from repo_root import ROOT\n"
        f"assert (ROOT / 'gate/test.sh').is_file(), ROOT\n"
        "open(__import__('os').environ['RUNLOG'], 'a').write('nested\\n')\n")
    (tree / "gate/proofs/w1/test-bad.sh").write_text("#!/bin/bash\n" + marker + "exit 1\n")
    (tree / "gate/proofs/w1/notes.txt").write_text("x\n")
    (tree / "outside.sh").write_text("#!/bin/bash\n")
    return tree


def gate(tree: Path, shard: str, log: Path):
    env = dict(os.environ, GATE_SHARD=shard, GATE_ANSIBLE_PLAYBOOK="true",
               GATE_PYTHON=sys.executable, RUNLOG=str(log), GATE_QUIET="1")
    return subprocess.run(["bash", "gate/test.sh"], cwd=tree, env=env,
                          capture_output=True, text=True)


def run_all(tree: Path, active: str, tmp: Path):
    """Run every shard; return (exit codes, list of items run, in any order)."""
    (tree / "gate/proofs/active").write_text(active)
    log = tmp / "runlog"
    log.write_text("")
    codes = [gate(tree, f"{k}/{SHARDS}", log).returncode for k in range(1, SHARDS + 1)]
    return codes, sorted(log.read_text().split())


def check(tree: Path):
    return subprocess.run([sys.executable, "gate/proofs.py", "check"], cwd=tree,
                          capture_output=True, text=True)


def main() -> int:
    failures = []

    def expect(ok, what):
        if not ok:
            failures.append(what)

    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        tree = build(tmp)
        perm = "gate/test-perm.sh"

        codes, ran = run_all(tree, "gate/proofs/w1/test-a.sh\n", tmp)
        expect(set(codes) == {0}, f"listed proof run failed: {codes}")
        expect(sorted(ran) == sorted([perm, "gate/proofs/w1/test-a.sh"]),
               f"listed proof runs, unlisted does not: {ran}")

        for body in ("", "\n\n", "# nothing\n  # indented\n\n"):
            codes, ran = run_all(tree, body, tmp)
            expect(set(codes) == {0} and ran == [perm], f"list {body!r} selects none: {codes} {ran}")
            expect(check(tree).returncode == 0, f"list {body!r} passes lint")
        (tree / "gate/proofs/active").unlink()
        expect(check(tree).returncode == 0, "missing active passes lint")

        dup = ("gate/proofs/w1/test-owner's.sh\ngate/proofs/gate/test-nested.py\ngate/proofs/w1/test-a.sh\n# c\n\ngate/proofs/w1/test-b.sh\n"
               "gate/proofs/w1/../w1/test-a.sh\ngate/proofs/w1/test-c.sh\n"
               "gate/proofs/w1/test-d.sh\ngate/proofs/w1/test-b.sh\n")
        codes, ran = run_all(tree, dup, tmp)
        want = sorted([perm, "gate/proofs/w1/test-owner's.sh", "nested"]
                      + [f"gate/proofs/w1/test-{n}.sh" for n in "abcd"])
        expect(set(codes) == {0} and ran == want, f"each proof once across shards: {codes} {ran}")

        invalid = ["gate/proofs/w1/missing.sh", "gate/proofs/w1/notes.txt", "outside.sh",
                   "../outside.sh", "gate/proofs/w1", "gate/test-perm.sh"]
        for entry in invalid:
            (tree / "gate/proofs/active").write_text(f"# c\ngate/proofs/w1/test-a.sh\n{entry}\n")
            res = check(tree)
            expect(res.returncode == 1 and ":3:" in res.stdout and entry in res.stdout,
                   f"invalid entry {entry!r} fails lint at line 3: {res.stdout!r}")

        (tree / "gate/proofs/active").write_bytes(b"\xff\xfe\n")
        log = tmp / "runlog"
        log.write_text("")
        res = gate(tree, "1/1", log)
        expect(res.returncode != 0 and log.read_text() == "",
               f"selector failure fails the shard before any suite: {res.returncode}")

        codes, _ = run_all(tree, "gate/proofs/w1/test-bad.sh\n", tmp)
        expect(1 in codes, f"a failing proof fails the gate: {codes}")

    for f in failures:
        print("FAIL:", f)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
