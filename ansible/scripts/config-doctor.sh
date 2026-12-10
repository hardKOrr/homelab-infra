#!/usr/bin/env bash
# config-doctor.sh -- run config_doctor.py, the check of the authored config/ tree, with a
# Python that has PyYAML. Its header says what it checks and how it reports.
#
# Usage:
#   bash ansible/scripts/config-doctor.sh [config-dir]
#
# config-dir defaults to <repo>/config.

set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
config_dir="${1:-$(cd -- "$script_dir/../.." && pwd)/config}"

py_bin="$(bash "$script_dir/resolve-python.sh")" || exit 1

exec "$py_bin" "$script_dir/config_doctor.py" "$config_dir" "$script_dir/../.."
