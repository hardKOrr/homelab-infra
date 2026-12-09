#!/usr/bin/env python3
"""#1145: run the creation-seam ownership regression cases."""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT

runpy.run_path(str(ROOT / "gate/test-guest-placement.py"))["verify_creation_ownership"]()
print("Guest ownership: all creation seams pass")
