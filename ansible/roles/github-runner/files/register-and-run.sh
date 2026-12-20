#!/bin/bash
# Start one GitHub Actions runner. The first start registers it with the registration token
# Deploy left in /state (then deletes it); later starts reuse the credentials kept there.
# Environment: RUNNER_URL (repository URL), RUNNER_NAME, RUNNER_LABELS.
set -euo pipefail
cd /home/runner
files=(.runner .credentials .credentials_rsaparams)
for f in "${files[@]}"; do
  [ -f "/state/$f" ] && cp "/state/$f" "./$f"
done
if [ ! -f .runner ]; then
  if [ ! -s /state/.registration-token ]; then
    echo "no saved registration and no registration token: run Deploy again" >&2
    exit 1
  fi
  ./config.sh --unattended --replace --no-default-labels \
    --url "$RUNNER_URL" --token "$(cat /state/.registration-token)" \
    --name "$RUNNER_NAME" --labels "$RUNNER_LABELS"
  rm -f /state/.registration-token
  for f in "${files[@]}"; do
    cp "./$f" "/state/$f"
  done
fi
exec ./run.sh
