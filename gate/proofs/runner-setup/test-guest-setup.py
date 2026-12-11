#!/usr/bin/env python3
"""Exercise the shipped guest launcher with real git and stubbed package operations."""
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[3]
boot = (ROOT / 'rundeck/bootstrap-rundeck.sh').read_text()
guest = boot.split("bash -s <<'GUEST'\n", 1)[1].split('\nGUEST', 1)[0]
setup = (ROOT / 'rundeck/runner-setup.sh').read_text()
assert '$REPO_DIR/rundeck/preserve-tls-env.py' not in setup
assert '"$SETUP_REPO/rundeck/preserve-tls-env.py"' in setup
assert 'rjr_files="$SETUP_REPO/ansible/files/runner"' in setup
assert setup.count('git clone') == 1, 'only the job checkout needs another clone'
assert 'exec ' not in guest, 'the parent must retain its EXIT trap'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs)


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    source = root / 'source'
    source.mkdir()
    run('git', 'init', '-q', '-b', 'fixture', str(source))
    run('git', '-C', str(source), 'config', 'user.email', 'fixture@example.invalid')
    run('git', '-C', str(source), 'config', 'user.name', 'Fixture')
    (source / 'rundeck').mkdir()
    script = source / 'rundeck/runner-setup.sh'
    script.write_text('echo stale > "$RESULT"\n')
    run('git', '-C', str(source), 'add', '.')
    run('git', '-C', str(source), 'commit', '-qm', 'initial')
    script.write_text('''set -eu
[ "$RD_PROJECT" = fixture-project ]
[ "$REPO_BRANCH" = fixture ]
[ "$REPO_DIR" != "$(pwd)" ]
printf 'branch-head' > "$RESULT"
exit "$SETUP_EXIT"
''')
    run('git', '-C', str(source), 'commit', '-qam', 'branch head')
    bin_dir = root / 'bin'
    bin_dir.mkdir()
    stubs = {
        'locale': 'echo en_US.utf8',
        'apt-get': 'exit "$APT_EXIT"',
        'mktemp': '/usr/bin/mktemp -d "$TEMP_ROOT/clone.XXXXXXXX"',
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)
    # The production launcher prepends /usr/local/bin, which contains no stubs.
    for case, apt_exit, setup_exit, clone_ok in (
        ('success', 0, 0, True), ('setup failure', 0, 19, True),
        ('package failure', 23, 0, True), ('clone failure', 0, 0, False),
    ):
        key = root / 'retained-key'
        key.write_text('fixture key')
        result = root / 'result'
        result.unlink(missing_ok=True)
        env = dict(os.environ, PATH=f'{bin_dir}:/usr/bin:/bin',
                   REPO_URL=str(source) if clone_ok else str(root / 'missing'),
                   REPO_BRANCH='fixture', REPO_DIR=str(root / 'job-owned'),
                   RD_PROJECT='fixture-project', RECOVERY_SSH_KEY_PATH=str(key),
                   TEMP_ROOT=str(root), RESULT=str(result),
                   APT_EXIT=str(apt_exit), SETUP_EXIT=str(setup_exit))
        proc = subprocess.run(['bash', '-c', guest], env=env, capture_output=True, text=True)
        assert (proc.returncode == 0) == (case == 'success'), (case, proc.stderr)
        assert not key.exists(), f'{case}: retained key leaked'
        assert not list(root.glob('clone.*')), f'{case}: clone leaked'
        if apt_exit == 0 and clone_ok:
            assert result.read_text() == 'branch-head', case
print('guest setup proof: branch head, environment and cleanup on all exit paths passed')
