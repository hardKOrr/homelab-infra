#!/usr/bin/env python3
"""Immich's saved MediaLocation must move with its asset paths (#1358 live failure).

Execute the production UPDATE with SQLite's SQL-compatible prefix operations and small
JSON adapters. PostgreSQL's DO block and jsonb types are additionally exercised live.
"""
import json
import sqlite3
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / "repo_root.py").is_file())))
from repo_root import ROOT

step = yaml.safe_load((ROOT / "ansible/roles/immich/tasks/migrate-paths.yml").read_text())[1]
script = step["ansible.builtin.command"]["stdin"]
start = script.index("UPDATE public.system_metadata")
statement = script[start:script.index(";", start) + 1]
statement = statement.replace("public.system_metadata x", "system_metadata AS x")
statement = statement.replace("x.value::jsonb", "x.value")
for alias in ("m", "p"):
    statement = statement.replace(
        f"left(x.value->>'location', length({alias}.src) + 1)",
        f"substr(x.value->>'location', 1, length({alias}.src) + 1)")
db = sqlite3.connect(":memory:")
db.create_function("to_jsonb", 1, lambda value: value)
def jsonb_set(value, path, replacement):
    assert path == "{location}"
    return json.dumps(json.loads(value) | {"location": replacement})
db.create_function("jsonb_set", 3, jsonb_set)
db.execute("CREATE TABLE system_metadata (key text, value text)")
db.execute("CREATE TABLE migrate_paths (src text, dst text)")
db.executemany("INSERT INTO migrate_paths VALUES (?, ?)",
               [("/source", "/data"), ("/source/library", "/library")])
for source, expected in [("/source", "/data"), ("/source/upload", "/data/upload"),
                         ("/source/library/photos", "/library/photos"),
                         ("/source2", "/source2"), ("/unmapped", "/unmapped")]:
    db.execute("DELETE FROM system_metadata")
    payload = json.dumps({"location": source, "preserved": True})
    db.executemany("INSERT INTO system_metadata VALUES (?, ?)",
                   [("MediaLocation", payload), ("other-metadata", payload)])
    db.execute(statement)
    values = dict(db.execute("SELECT key, value FROM system_metadata"))
    assert json.loads(values["MediaLocation"]) == {"location": expected, "preserved": True}
    assert values["other-metadata"] == payload
print("immich migration: saved media root follows longest prefix, other metadata preserved PASS")
