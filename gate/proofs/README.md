# Proofs

A proof is a `test-*.py` or `test-*.sh` file that shows one work item does what it claims.
`gate/proofs/active` lists the proofs the test gate runs now, one path per line relative to
the repository root (blank lines and `#` lines are ignored); lint rejects an entry that is
not such a file inside this directory. A proof finds the repository root with
`ROOT` from [`gate/repo_root.py`](../repo_root.py), whatever its depth; the import snippet is in that file.

- A worker writes proofs of its work in `gate/proofs/<work-item>/`; the existing suites
  migrated by #1033 use `gate/proofs/<app>/`.
- It replaces the contents of `active` with its own proofs, clears the list when its work
  has none, and leaves every other proof file in place.
- Anyone may list an earlier proof again to re-run it.
- When a failure an earlier proof covered comes back, that proof moves into `gate/test-*`,
  with a docstring that names the failure.
- When a lab failure recorded in the operator's knowledge file turns out to be a repository
  defect, its fix adds a `gate/test-*` suite whose docstring names that failure.
