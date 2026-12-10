#!/usr/bin/env python3
"""#1181: run the permanent Watchtower removal regression for this work item."""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

runpy.run_path(str(ROOT / 'gate/test-remove-watchtower.py'), run_name='__main__')
