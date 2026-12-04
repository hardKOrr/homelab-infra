"""The repository root, found from this helper's own location (`gate/repo_root.py`).

A suite or proof, at any depth under `gate/` (even in a folder named `gate`), does:

    import sys; from pathlib import Path
    sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                                if (p / "repo_root.py").is_file())))
    from repo_root import ROOT
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
