#!/bin/bash
# Test gate: --syntax-check every playbook, then the logic suites.
set -uo pipefail

# STDIN IS CLOSED FOR THE WHOLE GATE, DELIBERATELY. See the same note in gate/lint.sh:
# the syntax-check pass runs executables it finds in the tree, one of which reads stdin
# and will block forever on an open one. `< /dev/null` turns that into an immediate EOF.
exec < /dev/null

# Quiet unless a person is watching or CI runs it: stdout that is not a terminal (an LLM
# agent's tool call) selects GATE_QUIET=1; GATE_QUIET=0 forces the full output.
if [ -z "${GATE_QUIET+x}" ] && [ -z "${CI:-}" ] && [ ! -t 1 ]; then
    GATE_QUIET=1
fi
[ "${GATE_QUIET:-}" != 0 ] || GATE_QUIET=
export GATE_QUIET

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$repo"

cd ansible

# See gate/lint.sh for the ANSIBLE_CONFIG world-writable-directory rationale.
# Derived from $PWD so it works on any machine/checkout location.
export ANSIBLE_CONFIG="$PWD/ansible.cfg"

# Neutralise the Proxmox dynamic inventory (see lint.sh) so no live inventory is touched.
export ANSIBLE_INVENTORY="$repo/gate/fixtures/localhost.ini"

mapfile -t playbooks < <(find playbooks -name "*.yml")

# Refuse to report success when no playbooks were found.
if [ "${#playbooks[@]}" -eq 0 ]; then
    echo "ERROR: find playbooks -name *.yml matched zero files; refusing to report a false pass." >&2
    exit 1
fi

rc=0

# Every check below is independent, so both phases run in parallel. Output goes to a file
# per check and is replayed in order afterwards: interleaved writes from parallel children
# are unreadable, and a failure's diagnostic is the whole point.
GATE_TMP="$(mktemp -d "${TMPDIR:-/tmp}/homelab-gate-test.XXXXXX")"
trap 'rm -rf -- "$GATE_TMP"' EXIT
GATE_ANSIBLE_PLAYBOOK="${GATE_ANSIBLE_PLAYBOOK:-$HOME/.venvs/homelab-ansible/bin/ansible-playbook}"
GATE_PYTHON="${GATE_PYTHON:-$HOME/.venvs/homelab-ansible/bin/python}"
export GATE_TMP GATE_ANSIBLE_PLAYBOOK GATE_PYTHON
jobs="${GATE_JOBS:-$(nproc 2>/dev/null || echo 4)}"

# Runs the command after $1 (the item's name) with its log in $GATE_TMP; a .fail
# marker records failure.
gate_run_one() {
    local item="$1" slug="${1//\//__}"
    shift
    if "$@" > "$GATE_TMP/$slug.log" 2>&1; then
        return 0
    fi
    : > "$GATE_TMP/$slug.fail"
    return 1
}
gate_check_one() {
    gate_run_one "$1" "$GATE_ANSIBLE_PLAYBOOK" --syntax-check -i localhost, "$1"
}
gate_suite_one() {
    case "$1" in
        *.sh) gate_run_one "$1" bash "$1" ;;
        *) gate_run_one "$1" "$GATE_PYTHON" "$1" ;;
    esac
}
export -f gate_run_one gate_check_one gate_suite_one

# Replays each item's verdict and, for a failure, its whole log. GATE_QUIET=1 drops the
# per-item "ok" lines and prints one count instead.
gate_report() {
    local item slug passed=0
    for item in "$@"; do
        slug="${item//\//__}"
        if [ -e "$GATE_TMP/$slug.fail" ]; then
            rc=1
            echo "== FAIL $item"
            cat "$GATE_TMP/$slug.log"
        elif [ -n "${GATE_QUIET:-}" ]; then
            passed=$((passed + 1))
        else
            echo "== ok   $item"
        fi
    done
    [ -z "${GATE_QUIET:-}" ] || echo "== $passed of $# ok"
}

# GATE_SHARD=k/n runs the k-th of n slices, so CI can spread the gate over several
# runners: shard 1 also syntax-checks, and suite i belongs to shard (i mod n) + 1.
shard="${GATE_SHARD:-1/1}"
shard_k="${shard%/*}" shard_n="${shard#*/}"
if ! [[ "$shard_k" =~ ^[1-9][0-9]*$ && "$shard_n" =~ ^[1-9][0-9]*$ ]] || [ "$shard_k" -gt "$shard_n" ]; then
    echo "ERROR: GATE_SHARD must be k/n with 1 <= k <= n, not '$shard'." >&2
    exit 1
fi

if [ "$shard_k" -eq 1 ]; then
    echo "Syntax-checking with $jobs parallel job(s)."
    printf '%s\n' "${playbooks[@]}" | xargs -P "$jobs" -I{} bash -c 'gate_check_one "$@"' _ {}
    gate_report "${playbooks[@]}"
fi

# Every gate/test-* script is a suite, so a new one runs without being listed here.
# The proof lines are validated by lint, so an entry that is not a proof is skipped here.
cd "$repo"
mapfile -t all_suites < <(find gate -maxdepth 1 -name 'test-*' \( -name '*.py' -o -name '*.sh' \) | sort)
# Plus the proofs gate/proofs/active lists (each once, however often it is listed).
if ! proof_list="$(python3 gate/proofs.py list "$repo")"; then
    echo "ERROR: gate/proofs.py list failed; refusing to run without the listed proofs." >&2
    exit 1
fi
proofs=()
[ -z "$proof_list" ] || mapfile -t proofs <<< "$proof_list"
[ "${#proofs[@]}" -eq 0 ] || all_suites+=("${proofs[@]}")
suites=()
for i in "${!all_suites[@]}"; do
    [ $(( i % shard_n + 1 )) -eq "$shard_k" ] && suites+=("${all_suites[$i]}")
done
echo "Running ${#suites[@]} of ${#all_suites[@]} logic suites (shard $shard) with $jobs parallel job(s)."
printf '%s\0' "${suites[@]}" | xargs -0 -P "$jobs" -I{} bash -c 'gate_suite_one "$@"' _ {}
gate_report "${suites[@]}"
exit $rc
