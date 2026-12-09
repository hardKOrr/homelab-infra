#!/usr/bin/env python3
"""Prove issue #1149's mount retry cases without the full Ansible fixture."""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from repo_root import ROOT

runpy.run_path(str(ROOT / "gate/test-restore-swap.py"))["interrupted_mount_swaps"]()
