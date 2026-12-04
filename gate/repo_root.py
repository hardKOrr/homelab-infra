"""Find the repository root from any file under `gate/`, at any depth.

A suite or proof does:

    import sys; from pathlib import Path
    sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if p.name == "gate")))
    from repo_root import repo_root
    ROOT = repo_root(__file__)
"""

from pathlib import Path


def repo_root(start: str) -> Path:
    """The parent of the nearest `gate` directory above `start`."""
    for parent in Path(start).resolve().parents:
        if parent.name == "gate":
            return parent.parent
    raise RuntimeError(f"{start} is not under a gate/ directory")
