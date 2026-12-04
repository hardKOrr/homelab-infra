#!/usr/bin/env python3
"""Read `gate/proofs/active`: the proofs the test gate runs now.

    proofs.py list [ROOT]   print each listed proof once, relative to ROOT, in order
    proofs.py check [ROOT]  exit 1, naming the line, for an entry that is not a regular
                            test-*.py or test-*.sh file inside gate/proofs/

One entry per line, relative to the repository root; blank lines and `#` lines are ignored.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_root import repo_root  # noqa: E402


def entries(root: Path):
    """Yield (line number, entry, resolved path or None, error or None)."""
    active = root / "gate/proofs/active"
    if not active.is_file():
        return
    base = (root / "gate/proofs").resolve()
    for n, raw in enumerate(active.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        path = (root / line).resolve()
        error = None
        if not path.is_file():
            error = "is not an existing regular file"
        elif base not in path.parents:
            error = "resolves outside gate/proofs/"
        elif not (path.name.startswith("test-") and path.suffix in (".py", ".sh")):
            error = "is not a test-*.py or test-*.sh file"
        yield n, line, path, error


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    root = Path(argv[2]).resolve() if len(argv) > 2 else repo_root(__file__)
    if mode == "list":
        seen = set()
        for _, _, path, error in entries(root):
            if error is None and path not in seen:
                seen.add(path)
                print(path.relative_to(root))
        return 0
    if mode == "check":
        bad = 0
        for n, line, _, error in entries(root):
            if error:
                print(f"gate/proofs/active:{n}: '{line}' {error}")
                bad += 1
        return 1 if bad else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
