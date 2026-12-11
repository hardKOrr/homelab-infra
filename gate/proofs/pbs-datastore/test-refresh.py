#!/usr/bin/env python3
"""Regression for #1212: preserve valid PBS datastores, repair backreferences and converge."""
import runpy
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / "repo_root.py").is_file())))
from repo_root import ROOT
runpy.run_path(str(ROOT / "gate/proofs/pbs-encryption/test-pbs-encryption.py"))["check_refresh"]()
print("PBS datastore refresh: Kubernetes and files preserve, repair and converge")
